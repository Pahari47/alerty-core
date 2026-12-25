"""Claim one alert event, or deliver one due notification.

Flushes and does not commit. The forwarder owns the transaction. Network
errors that are ``DeliveryError`` are recorded here. Any other exception
propagates so the caller can roll back.
"""

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.config import settings
from alertify.db.models.delivery import Channel, Event, Notification, NotificationAttempt
from alertify.db.models.enums import (
    AlertMode,
    EventType,
    NotificationAttemptStatus,
    NotificationStatus,
)
from alertify.db.models.monitoring import Incident, Monitor, Project
from alertify.monitors.channels import channels_for_alert
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import AlertMessage
from alertify.reports.format import format_duration

Sender = Callable[[AlertMessage, Channel], Awaitable[None]]

_DELIVERABLE = (EventType.MONITOR_DOWN.value, EventType.MONITOR_RECOVERED.value)
_ERROR_LIMIT = 500
_BACKOFF_CAP_SECONDS = 960
_RECOVERY_WINDOW = timedelta(minutes=2)


async def enqueue_one(session: AsyncSession, now: datetime) -> Event | None:
    """Lock one unprocessed down or recovered event and insert its notifications.

    The monitor's resulting channel set is read now. No attached group and a
    set that was never replaced alerts every enabled channel in that workspace.
    Otherwise each distinct enabled channel stored on the monitor or currently
    in an attached group is eligible. A down event inserts one pending row for
    every eligible channel. A recovery event inserts a row only when that
    channel's alert_mode is down_and_recovery. An event with none left is
    marked processed and returned. Returns None when nothing is waiting. Does
    not select an event that already has notifications.
    """
    moment = _require_aware(now)
    already_queued = (
        select(Notification.id)
        .where(Notification.event_id == Event.id)
        .correlate(Event)
        .exists()
    )
    event = await session.scalar(
        select(Event)
        .where(
            Event.type.in_(_DELIVERABLE),
            Event.processed_at.is_(None),
            ~already_queued,
        )
        .order_by(Event.created_at, Event.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if event is None:
        return None
    return await _enqueue_locked_event(session, event, moment)


async def enqueue_by_id(
    session: AsyncSession,
    event_id: uuid.UUID,
    now: datetime,
) -> Event | None:
    """Lock one event by id and insert its notifications when it still needs them.

    Missing or already processed events are returned unchanged, or None when
    the row is gone. An event that already has notifications is left as it is.
    Does not commit.
    """
    moment = _require_aware(now)
    event = await session.scalar(
        select(Event)
        .where(Event.id == event_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if event is None:
        return None
    if event.processed_at is not None or event.type not in _DELIVERABLE:
        return event
    already = await session.scalar(
        select(Notification.id).where(Notification.event_id == event.id).limit(1)
    )
    if already is not None:
        return event
    return await _enqueue_locked_event(session, event, moment)


async def _enqueue_locked_event(
    session: AsyncSession,
    event: Event,
    now: datetime,
) -> Event:
    channels = await channels_for_alert(session, event.workspace_id, event.monitor_id)
    if event.type == EventType.MONITOR_RECOVERED.value:
        channels = [
            channel
            for channel in channels
            if channel.alert_mode == AlertMode.DOWN_AND_RECOVERY.value
        ]
    if not channels:
        event.processed_at = now
        await session.flush()
        return event
    for channel in channels:
        session.add(
            Notification(
                workspace_id=event.workspace_id,
                event_id=event.id,
                channel_id=channel.id,
                status=NotificationStatus.PENDING.value,
                attempt_count=0,
                next_attempt_at=None,
            )
        )
    await session.flush()
    return event


async def deliver_one(
    session: AsyncSession,
    now: datetime,
    *,
    sender: Sender,
    max_attempts: int = 5,
) -> Notification | None:
    """Lock one due pending notification, send it, and record the attempt.

    The pending row must already be committed by the caller. This function
    still runs inside the caller's transaction: it flushes and does not commit.
    A ``DeliveryError`` is stored on the row and returned. Any other exception
    propagates with the row left unchanged.
    """
    moment = _require_aware(now)
    notification = await session.scalar(
        select(Notification)
        .where(
            Notification.status == NotificationStatus.PENDING.value,
            or_(
                Notification.next_attempt_at.is_(None),
                Notification.next_attempt_at <= moment,
            ),
        )
        .order_by(
            Notification.next_attempt_at.asc().nulls_first(),
            Notification.created_at,
            Notification.id,
        )
        .limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if notification is None:
        return None
    return await _deliver_locked(session, notification, moment, sender, max_attempts)


async def deliver_by_id(
    session: AsyncSession,
    notification_id: uuid.UUID,
    now: datetime,
    *,
    sender: Sender,
    max_attempts: int = 5,
) -> Notification | None:
    """Lock one notification by id and deliver it when it is still due.

    Returns None when the row is missing, not pending, or not yet due.
    Does not commit.
    """
    moment = _require_aware(now)
    notification = await session.scalar(
        select(Notification)
        .where(Notification.id == notification_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if notification is None:
        return None
    if notification.status != NotificationStatus.PENDING.value:
        return None
    due_at = notification.next_attempt_at
    if due_at is not None and due_at > moment:
        return None
    return await _deliver_locked(session, notification, moment, sender, max_attempts)


async def _deliver_locked(
    session: AsyncSession,
    notification: Notification,
    moment: datetime,
    sender: Sender,
    max_attempts: int,
) -> Notification:
    channel = await _scoped(session, Channel, notification.channel_id, notification.workspace_id)
    event = await _scoped(session, Event, notification.event_id, notification.workspace_id)
    monitor = None
    if event is not None:
        monitor = await _scoped(session, Monitor, event.monitor_id, notification.workspace_id)
    if channel is None:
        await _record_failure(
            session,
            notification,
            event,
            moment,
            DeliveryError("Channel is missing", retryable=False),
            max_attempts,
        )
        return notification
    if not channel.enabled:
        await _record_failure(
            session,
            notification,
            event,
            moment,
            DeliveryError("Channel is disabled", retryable=False),
            max_attempts,
        )
        return notification
    if event is None or monitor is None:
        await _record_failure(
            session,
            notification,
            event,
            moment,
            DeliveryError("Alert target is missing", retryable=False),
            max_attempts,
        )
        return notification

    message = AlertMessage(
        monitor_name=monitor.name,
        event_type=event.type,
        occurred_at=event.created_at,
        monitor_id=monitor.id,
        workspace_id=notification.workspace_id,
        body=_payload_body(event.payload),
        description=_payload_description(event.payload),
        project_name=await _project_name(session, monitor),
        monitor_url=_monitor_url(monitor.id),
        down_for=await _down_for(session, monitor, event),
    )
    try:
        await sender(message, channel)
    except DeliveryError as exc:
        await _record_failure(session, notification, event, moment, exc, max_attempts)
        return notification

    notification.status = NotificationStatus.SENT.value
    notification.sent_at = moment
    notification.attempt_count += 1
    notification.last_error = None
    notification.next_attempt_at = None
    _add_attempt(
        session,
        notification,
        status=NotificationAttemptStatus.SENT.value,
        error=None,
    )
    await _close_if_finished(session, event, moment)
    return notification


async def _record_failure(
    session: AsyncSession,
    notification: Notification,
    event: Event | None,
    now: datetime,
    exc: DeliveryError,
    max_attempts: int,
) -> None:
    notification.attempt_count += 1
    error = _truncate(str(exc))
    notification.last_error = error
    terminal = (not exc.retryable) or notification.attempt_count >= max_attempts
    if terminal:
        notification.status = NotificationStatus.FAILED.value
    else:
        notification.status = NotificationStatus.PENDING.value
        notification.next_attempt_at = now + timedelta(seconds=_delay_seconds(notification.attempt_count))
    _add_attempt(
        session,
        notification,
        status=NotificationAttemptStatus.FAILED.value,
        error=error,
    )
    if terminal and event is not None:
        await _close_if_finished(session, event, now)
        return
    await session.flush()


async def _close_if_finished(session: AsyncSession, event: Event, now: datetime) -> None:
    """Mark the event processed when every notification is sent or failed."""
    await session.flush()
    pending = await session.scalar(
        select(Notification.id)
        .where(
            Notification.event_id == event.id,
            Notification.workspace_id == event.workspace_id,
            Notification.status == NotificationStatus.PENDING.value,
        )
        .limit(1)
    )
    if pending is None:
        event.processed_at = now
        await session.flush()


def _add_attempt(
    session: AsyncSession,
    notification: Notification,
    *,
    status: str,
    error: str | None,
) -> None:
    session.add(
        NotificationAttempt(
            workspace_id=notification.workspace_id,
            notification_id=notification.id,
            attempt_number=notification.attempt_count,
            status=status,
            error=error,
        )
    )


async def _scoped(
    session: AsyncSession,
    model: type[Channel] | type[Event] | type[Monitor],
    row_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> Channel | Event | Monitor | None:
    return await session.scalar(
        select(model).where(
            model.id == row_id,
            model.workspace_id == workspace_id,
        )
    )


def _delay_seconds(attempt: int) -> int:
    """Backoff for the attempt that just finished. Attempt 1 waits one minute."""
    shift = max(attempt - 1, 0)
    if shift >= 4:
        return _BACKOFF_CAP_SECONDS
    return 60 * (2 ** shift)


async def _project_name(session: AsyncSession, monitor: Monitor) -> str | None:
    """The project's name in this workspace. A missing row leaves it unset.

    The name is not logged, and a missing project does not fail the send.
    """
    if monitor.project_id is None:
        return None
    name = await session.scalar(
        select(Project.name).where(
            Project.id == monitor.project_id,
            Project.workspace_id == monitor.workspace_id,
        )
    )
    if not isinstance(name, str) or name == "":
        return None
    return name


def _monitor_url(monitor_id: uuid.UUID) -> str | None:
    """Dashboard link. A blank origin omits it. The URL is not logged."""
    origin = settings.frontend_origin.strip()
    if not origin:
        return None
    return f"{origin.rstrip('/')}/monitors/{monitor_id}"


async def _down_for(session: AsyncSession, monitor: Monitor, event: Event) -> str | None:
    """Recovery duration when the latest resolved incident matches this event.

    The incident must belong to this monitor and workspace, and its
    ``resolved_at`` must be within two minutes of the event. The formatted
    duration is not logged. A down event has no duration.
    """
    if event.type != EventType.MONITOR_RECOVERED.value:
        return None
    incident = await session.scalar(
        select(Incident)
        .where(
            Incident.monitor_id == monitor.id,
            Incident.workspace_id == monitor.workspace_id,
            Incident.resolved_at.is_not(None),
        )
        .order_by(Incident.resolved_at.desc())
        .limit(1)
    )
    if incident is None or incident.resolved_at is None:
        return None
    if abs(incident.resolved_at - event.created_at) > _RECOVERY_WINDOW:
        return None
    seconds = int((incident.resolved_at - incident.started_at).total_seconds())
    if seconds < 0:
        return None
    return format_duration(seconds)


def _payload_body(payload: object) -> str | None:
    """The event's stored ping body. Missing and blank values are omitted.

    The body is not logged.
    """
    return _payload_string(payload, "body")


def _payload_description(payload: object) -> str | None:
    """The event's stored runbook. Missing and blank values are omitted.

    The text is not logged.
    """
    return _payload_string(payload, "description")


def _payload_string(payload: object, key: str) -> str | None:
    if not isinstance(payload, dict):
        return None
    value = payload.get(key)
    if not isinstance(value, str) or value == "":
        return None
    return value


def _truncate(message: str) -> str:
    if len(message) <= _ERROR_LIMIT:
        return message
    return message[:_ERROR_LIMIT]


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now
