"""The only module that assigns ``monitor.status``.

| Transition | Result |
| --- | --- |
| create | new, no event |
| new + success | up, deadline set, ping.received processed |
| up + success | up, deadline moves, no event |
| down + success | up, incident closes, monitor.recovered unprocessed |
| paused + success | paused, last_ping_at updates, deadline stays empty, no event |
| new, up, or down + start | same status, deadline becomes now plus grace, last_ping_at unchanged, no event |
| paused + start | paused, deadline unchanged, no event |
| new or up + fail | down, one incident, one unprocessed monitor.down, deadline cleared |
| down + fail | down, still one open incident, no second event |
| paused + fail | paused, no incident |
| new or up + missed deadline | down, same effect as fail, no ping row |
| down or paused + missed deadline | unchanged |
| new, up, or down + pause | paused, deadline cleared, monitor.paused processed, payload from_status |
| paused + pause | MonitorConflict "Monitor is already paused" |
| paused + resume, never pinged | new, monitor.resumed processed, payload to_status new. Interval deadline stays empty. Cron deadline is next_deadline from now. |
| paused + resume, last_ping_at set, no open incident | up, fresh deadline from now (interval_deadline(interval, now, grace) or next_deadline for cron), monitor.resumed processed |
| paused + resume, open incident | down, deadline empty, incident stays open, monitor.resumed processed |
| new, up, or down + resume | MonitorConflict "Monitor is not paused" |

``monitor.down`` and ``monitor.recovered`` copy the monitor's latest non-null
ping body into the payload under ``body`` when one exists, and copy
``description`` when that text is non-empty. A missed deadline still inserts
no ping and uses that same copy. Other events omit both. The description is
not logged.

Each function flushes and does not commit. ``now`` must be timezone-aware.
"""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.delivery import Event
from alertify.db.models.enums import EventType, MonitorStatus, ScheduleType
from alertify.db.models.monitoring import Incident, Monitor, Ping
from alertify.monitors.errors import InvalidMonitor, MonitorConflict
from alertify.monitors.schedule import CronSchedule, interval_deadline, next_deadline

_OPEN_INCIDENT = "uq_incidents_one_open"
_RUNNING = (
    MonitorStatus.NEW.value,
    MonitorStatus.UP.value,
    MonitorStatus.DOWN.value,
)
_MARK_DOWN = (MonitorStatus.NEW.value, MonitorStatus.UP.value)


def begin(monitor: Monitor) -> None:
    """Set a newly created monitor to new. Create writes no event."""
    monitor.status = MonitorStatus.NEW.value


async def change_monitor_status(
    session: AsyncSession,
    monitor: Monitor,
    new_status: str,
    *,
    event_type: str,
    now: datetime,
    payload: dict[str, Any],
    processed: bool,
) -> Monitor:
    """Assign status and write the event, then flush."""
    moment = _require_aware(now)
    stored_payload = payload
    if event_type in (EventType.MONITOR_DOWN.value, EventType.MONITOR_RECOVERED.value):
        stored_payload = await _payload_with_body(session, monitor, payload)
    monitor.status = new_status
    session.add(
        Event(
            workspace_id=monitor.workspace_id,
            monitor_id=monitor.id,
            type=event_type,
            payload=stored_payload,
            processed_at=moment if processed else None,
        )
    )
    await session.flush()
    return monitor


async def mark_succeeded(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    """Apply a success ping. A paused monitor only records ``last_ping_at``."""
    moment = _require_aware(now)
    status = monitor.status
    if status == MonitorStatus.PAUSED.value:
        monitor.last_ping_at = moment
        await session.flush()
        return
    if status not in _RUNNING:
        raise ValueError(f"Unexpected monitor status: {status}")
    monitor.last_ping_at = moment
    monitor.next_expected_at = _deadline_after_success(monitor, moment)
    if status == MonitorStatus.UP.value:
        await session.flush()
        return
    if status == MonitorStatus.DOWN.value:
        await _resolve_open_incident(session, monitor, moment)
        await change_monitor_status(
            session,
            monitor,
            MonitorStatus.UP.value,
            event_type=EventType.MONITOR_RECOVERED.value,
            now=moment,
            payload={"from_status": MonitorStatus.DOWN.value},
            processed=False,
        )
        return
    if status != MonitorStatus.NEW.value:
        raise ValueError(f"Unexpected monitor status: {status}")
    await change_monitor_status(
        session,
        monitor,
        MonitorStatus.UP.value,
        event_type=EventType.PING_RECEIVED.value,
        now=moment,
        payload={},
        processed=True,
    )


async def mark_started(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    """Give a running monitor a grace window. Status and ``last_ping_at`` stay."""
    moment = _require_aware(now)
    status = monitor.status
    if status == MonitorStatus.PAUSED.value:
        await session.flush()
        return
    if status not in _RUNNING:
        raise ValueError(f"Unexpected monitor status: {status}")
    # Grace is a real duration on the UTC timeline for interval and cron.
    monitor.next_expected_at = moment + timedelta(seconds=monitor.grace_period_seconds)
    await session.flush()


async def mark_failed(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    """Fail a ping. Down and paused monitors are left as they are."""
    await _mark_down(session, monitor, now)


async def mark_missed(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    """Mark a missed deadline down. This does not insert a ping.

    The down event still copies the latest stored ping body when one exists,
    and the runbook when the monitor has one.
    """
    await _mark_down(session, monitor, now)


async def mark_monitor_down(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    """Mark a new or up monitor down, clear its deadline, and open one incident.

    Down, paused, and any other status return with the deadline, events, and
    incidents left as they are. Flushes and does not commit.
    """
    await _mark_down(session, monitor, now)


async def mark_paused(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    """Pause a running monitor, clear its deadline, and record a processed event."""
    moment = _require_aware(now)
    if monitor.status == MonitorStatus.PAUSED.value:
        raise MonitorConflict("Monitor is already paused")
    if monitor.status not in _RUNNING:
        raise ValueError(f"Unexpected monitor status: {monitor.status}")
    previous = monitor.status
    monitor.next_expected_at = None
    await change_monitor_status(
        session,
        monitor,
        MonitorStatus.PAUSED.value,
        event_type=EventType.MONITOR_PAUSED.value,
        now=moment,
        payload={"from_status": previous},
        processed=True,
    )


async def mark_resumed(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    """Resume a paused monitor and record a processed event.

    An open incident resumes down with no deadline. A monitor that has never
    pinged resumes new. Anything else resumes up, with a fresh window from
    ``now``.
    """
    moment = _require_aware(now)
    if monitor.status != MonitorStatus.PAUSED.value:
        raise MonitorConflict("Monitor is not paused")
    if await _has_open_incident(session, monitor):
        target = MonitorStatus.DOWN.value
    elif monitor.last_ping_at is None:
        target = MonitorStatus.NEW.value
    else:
        target = MonitorStatus.UP.value
    monitor.next_expected_at = _deadline_on_resume(monitor, moment, target)
    await change_monitor_status(
        session,
        monitor,
        target,
        event_type=EventType.MONITOR_RESUMED.value,
        now=moment,
        payload={"to_status": target},
        processed=True,
    )


async def _mark_down(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    moment = _require_aware(now)
    if monitor.status not in _MARK_DOWN:
        await session.flush()
        return
    previous = monitor.status
    monitor.next_expected_at = None
    await session.flush()
    await _open_incident(session, monitor, moment)
    await change_monitor_status(
        session,
        monitor,
        MonitorStatus.DOWN.value,
        event_type=EventType.MONITOR_DOWN.value,
        now=moment,
        payload={"from_status": previous},
        processed=False,
    )


async def _payload_with_body(
    session: AsyncSession,
    monitor: Monitor,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Add ``body`` and ``description`` when each is non-empty. Otherwise omit it.

    The text is not logged.
    """
    body = await _latest_ping_body(session, monitor)
    description = _stored_description(monitor)
    if body is None and description is None:
        return payload
    copied = dict(payload)
    if body is not None:
        copied["body"] = body
    if description is not None:
        copied["description"] = description
    return copied


def _stored_description(monitor: Monitor) -> str | None:
    """The runbook stored on the monitor. Empty is omitted. The text is not logged."""
    description = monitor.description
    if not isinstance(description, str) or description == "":
        return None
    return description


async def _latest_ping_body(session: AsyncSession, monitor: Monitor) -> str | None:
    """The newest non-null ping body for this monitor, scoped to its workspace."""
    body = await session.scalar(
        select(Ping.body)
        .where(
            Ping.workspace_id == monitor.workspace_id,
            Ping.monitor_id == monitor.id,
            Ping.body.is_not(None),
        )
        .order_by(Ping.received_at.desc(), Ping.id.desc())
        .limit(1)
    )
    if not isinstance(body, str) or body == "":
        return None
    return body


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now


def _deadline_after_success(monitor: Monitor, now: datetime) -> datetime:
    grace = monitor.grace_period_seconds
    if monitor.schedule_type == ScheduleType.CRON.value:
        expression = monitor.cron_expression
        zone = monitor.timezone
        if expression is None or zone is None:
            raise ValueError("Cron schedule requires expression and timezone.")
        deadline = next_deadline(
            CronSchedule(expression=expression, timezone=zone),
            now,
            grace,
        )
        if deadline is None:
            raise ValueError("Cron schedule did not produce a deadline.")
        return deadline
    seconds = monitor.interval_seconds
    if seconds is None:
        raise ValueError("Interval must be a whole number of seconds.")
    return interval_deadline(seconds, now, grace)


def _deadline_on_resume(monitor: Monitor, now: datetime, target: str) -> datetime | None:
    if target == MonitorStatus.DOWN.value:
        return None
    grace = monitor.grace_period_seconds
    if monitor.schedule_type == ScheduleType.CRON.value:
        return next_deadline(_cron_schedule(monitor), now, grace)
    if target == MonitorStatus.NEW.value:
        return None
    return interval_deadline(_interval_seconds(monitor), now, grace)


def _cron_schedule(monitor: Monitor) -> CronSchedule:
    if monitor.cron_expression is None or monitor.timezone is None:
        raise InvalidMonitor("Cron schedule requires expression and timezone.")
    return CronSchedule(expression=monitor.cron_expression, timezone=monitor.timezone)


def _interval_seconds(monitor: Monitor) -> int:
    if monitor.interval_seconds is None:
        raise InvalidMonitor("Interval must be a whole number of seconds.")
    return monitor.interval_seconds


async def _resolve_open_incident(
    session: AsyncSession,
    monitor: Monitor,
    now: datetime,
) -> None:
    incident = await session.scalar(
        select(Incident).where(
            Incident.monitor_id == monitor.id,
            Incident.workspace_id == monitor.workspace_id,
            Incident.resolved_at.is_(None),
        )
    )
    if incident is not None:
        incident.resolved_at = now


async def _open_incident(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    existing = await session.scalar(
        select(Incident.id).where(
            Incident.monitor_id == monitor.id,
            Incident.workspace_id == monitor.workspace_id,
            Incident.resolved_at.is_(None),
        )
    )
    if existing is not None:
        return
    incident = Incident(
        workspace_id=monitor.workspace_id,
        monitor_id=monitor.id,
        started_at=now,
    )
    try:
        async with session.begin_nested():
            session.add(incident)
            await session.flush()
    except IntegrityError as exc:
        if incident in session:
            session.expunge(incident)
        # A concurrent insert already holds the one open incident. Keep it.
        if _constraint_name(exc) != _OPEN_INCIDENT:
            raise


async def _has_open_incident(session: AsyncSession, monitor: Monitor) -> bool:
    found = await session.scalar(
        select(Incident.id).where(
            Incident.workspace_id == monitor.workspace_id,
            Incident.monitor_id == monitor.id,
            Incident.resolved_at.is_(None),
        )
    )
    return found is not None


def _constraint_name(exc: IntegrityError) -> str | None:
    orig = getattr(exc, "orig", None)
    seen: set[int] = set()
    while orig is not None and id(orig) not in seen:
        seen.add(id(orig))
        name = getattr(orig, "constraint_name", None)
        if name:
            return str(name)
        orig = getattr(orig, "orig", None) or getattr(orig, "__cause__", None)
    text = str(exc.orig) if exc.orig is not None else str(exc)
    if _OPEN_INCIDENT in text:
        return _OPEN_INCIDENT
    return None
