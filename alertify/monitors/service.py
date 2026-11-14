"""Create, update, pause, resume, and mark down heartbeat monitors.

Status changes after create go through ``change_monitor_status``. This module
flushes and does not commit.
"""

import re
import secrets
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import any_, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.delivery import Event
from alertify.db.models.enums import CheckType, EventType, MonitorStatus, ScheduleType
from alertify.db.models.monitoring import Incident, Monitor, Project
from alertify.monitors.errors import InvalidMonitor, MonitorConflict, MonitorNotFound, ProjectNotFound
from alertify.monitors.schedule import (
    CronSchedule,
    IntervalSchedule,
    interval_deadline,
    next_deadline,
    parse_schedule,
    validate_grace,
)

_NAME_MAX = 200
_TAG_MAX = 32
_TAG_LIMIT = 10
_TAG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_PING_TOKEN_ATTEMPTS = 4  # first insert, then up to 3 new tokens
_PING_TOKEN_CONSTRAINT = "uq_monitors_ping_token"
_OPEN_INCIDENT = "uq_incidents_one_open"
_MARK_DOWN = (MonitorStatus.NEW.value, MonitorStatus.UP.value)


class _UnsetType:
    pass


_UNSET = _UnsetType()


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
    monitor.status = new_status
    session.add(
        Event(
            workspace_id=monitor.workspace_id,
            monitor_id=monitor.id,
            type=event_type,
            payload=payload,
            processed_at=now if processed else None,
        )
    )
    await session.flush()
    return monitor


async def mark_monitor_down(
    session: AsyncSession,
    monitor: Monitor,
    now: datetime,
) -> None:
    """Mark a new or up monitor down, clear its deadline, and open one incident.

    Down, paused, and any other status return with the deadline, events, and
    incidents left as they are. Flushes and does not commit.
    """
    moment = _require_aware(now)
    if monitor.status not in _MARK_DOWN:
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


async def create_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    name: str,
    grace_period_seconds: int,
    project_id: uuid.UUID | None,
    tags: list[str],
    schedule: object,
    now: datetime,
) -> Monitor:
    """Insert a heartbeat monitor. An interval waits for the first ping."""
    cleaned_name = _require_name(name)
    cleaned_tags = _normalize_tags(tags)
    grace = validate_grace(grace_period_seconds)
    parsed = parse_schedule(schedule)
    if project_id is not None:
        await _require_project(session, workspace_id, project_id)

    monitor = Monitor(
        workspace_id=workspace_id,
        project_id=project_id,
        name=cleaned_name,
        check_type=CheckType.HEARTBEAT.value,
        status=MonitorStatus.NEW.value,
        grace_period_seconds=grace,
        tags=cleaned_tags,
        ping_token=secrets.token_urlsafe(32),
    )
    _apply_schedule(monitor, parsed)
    if isinstance(parsed, CronSchedule):
        monitor.next_expected_at = next_deadline(parsed, now, grace)
    else:
        monitor.next_expected_at = None
    await _insert_with_unique_token(session, monitor)
    await session.refresh(monitor)
    return monitor


async def get_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
) -> Monitor:
    """Return the monitor in this workspace, or the same error as a missing id."""
    monitor = await session.scalar(
        select(Monitor).where(
            Monitor.id == monitor_id,
            Monitor.workspace_id == workspace_id,
        )
    )
    if monitor is None:
        raise MonitorNotFound
    return monitor


async def list_monitors(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    project_id: uuid.UUID | None = None,
    tag: str | None = None,
) -> list[Monitor]:
    """List workspace monitors, newest first. A tag is normalized like a write."""
    normalized_tag = _normalize_tag(tag) if tag is not None else None
    if project_id is not None:
        await _require_project(session, workspace_id, project_id)

    statement = select(Monitor).where(Monitor.workspace_id == workspace_id)
    if project_id is not None:
        statement = statement.where(Monitor.project_id == project_id)
    if normalized_tag is not None:
        statement = statement.where(literal(normalized_tag) == any_(Monitor.tags))
    statement = statement.order_by(Monitor.created_at.desc(), Monitor.id.desc())
    return list(await session.scalars(statement))


async def update_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    *,
    now: datetime,
    name: str | None | _UnsetType = _UNSET,
    grace_period_seconds: int | None | _UnsetType = _UNSET,
    project_id: uuid.UUID | None | _UnsetType = _UNSET,
    tags: list[str] | None | _UnsetType = _UNSET,
    schedule: object | None = _UNSET,
) -> Monitor:
    """Apply the fields that were sent. Omitted fields stay as they are.

    ``project_id=None`` clears the project. Status is left unchanged. A paused
    monitor keeps ``next_expected_at`` null when its schedule or grace changes.
    """
    monitor = await get_monitor(session, workspace_id, monitor_id)
    new_name = _UNSET if isinstance(name, _UnsetType) else _require_name(name)
    new_grace = (
        _UNSET
        if isinstance(grace_period_seconds, _UnsetType)
        else validate_grace(grace_period_seconds)
    )
    new_tags = _UNSET if isinstance(tags, _UnsetType) else _normalize_tags(tags)
    new_schedule = _UNSET if schedule is _UNSET else parse_schedule(schedule)
    if not isinstance(project_id, _UnsetType) and project_id is not None:
        await _require_project(session, workspace_id, project_id)

    if isinstance(new_name, str):
        monitor.name = new_name
    if isinstance(new_tags, list):
        monitor.tags = new_tags
    if not isinstance(project_id, _UnsetType):
        monitor.project_id = project_id
    if isinstance(new_schedule, (IntervalSchedule, CronSchedule)):
        _apply_schedule(monitor, new_schedule)
    if isinstance(new_grace, int):
        monitor.grace_period_seconds = new_grace
    if schedule is not _UNSET or not isinstance(grace_period_seconds, _UnsetType):
        monitor.next_expected_at = _deadline_after_schedule_change(monitor, now)

    await session.flush()
    await session.refresh(monitor)
    return monitor


async def delete_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
) -> None:
    """Delete the monitor. The database cascades pings, incidents, and events."""
    monitor = await get_monitor(session, workspace_id, monitor_id)
    await session.delete(monitor)
    await session.flush()


async def pause_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    *,
    now: datetime,
) -> Monitor:
    """Pause a monitor that is not already paused and record a processed event."""
    monitor = await get_monitor(session, workspace_id, monitor_id)
    if monitor.status == MonitorStatus.PAUSED.value:
        raise MonitorConflict("Monitor is already paused")
    previous = monitor.status
    monitor.next_expected_at = None
    await change_monitor_status(
        session,
        monitor,
        MonitorStatus.PAUSED.value,
        event_type=EventType.MONITOR_PAUSED.value,
        now=now,
        payload={"from_status": previous},
        processed=True,
    )
    await session.refresh(monitor)
    return monitor


async def resume_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    *,
    now: datetime,
) -> Monitor:
    """Resume a paused monitor and record a processed event.

    An open incident resumes down with no deadline. A monitor that has never
    pinged resumes new. Anything else resumes up, with a fresh window from
    ``now``.
    """
    monitor = await get_monitor(session, workspace_id, monitor_id)
    if monitor.status != MonitorStatus.PAUSED.value:
        raise MonitorConflict("Monitor is not paused")

    if await _has_open_incident(session, workspace_id, monitor.id):
        target = MonitorStatus.DOWN.value
    elif monitor.last_ping_at is None:
        target = MonitorStatus.NEW.value
    else:
        target = MonitorStatus.UP.value

    monitor.next_expected_at = _deadline_on_resume(monitor, now, target)
    await change_monitor_status(
        session,
        monitor,
        target,
        event_type=EventType.MONITOR_RESUMED.value,
        now=now,
        payload={"to_status": target},
        processed=True,
    )
    await session.refresh(monitor)
    return monitor


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now


def _require_name(name: object) -> str:
    if not isinstance(name, str):
        raise InvalidMonitor("Name must be a string.")
    trimmed = name.strip()
    if not trimmed or len(trimmed) > _NAME_MAX:
        raise InvalidMonitor("Name must be between 1 and 200 characters.")
    return trimmed


def _normalize_tags(values: object) -> list[str]:
    if not isinstance(values, list):
        raise InvalidMonitor("Tags must be a list.")
    if len(values) > _TAG_LIMIT:
        raise InvalidMonitor("A monitor can have at most 10 tags.")
    tags: list[str] = []
    seen: set[str] = set()
    for value in values:
        tag = _normalize_tag(value)
        if tag in seen:
            raise InvalidMonitor("Tags must be unique.")
        seen.add(tag)
        tags.append(tag)
    return tags


def _normalize_tag(value: object) -> str:
    if not isinstance(value, str):
        raise InvalidMonitor("Tag must be a string.")
    tag = value.strip().lower()
    if len(tag) < 1 or len(tag) > _TAG_MAX or _TAG_PATTERN.fullmatch(tag) is None:
        raise InvalidMonitor(
            "Tag must be 1 to 32 characters: lowercase letters, digits, and single hyphens."
        )
    return tag


def _apply_schedule(monitor: Monitor, schedule: IntervalSchedule | CronSchedule) -> None:
    if isinstance(schedule, IntervalSchedule):
        monitor.schedule_type = ScheduleType.INTERVAL.value
        monitor.interval_seconds = schedule.interval_seconds
        monitor.cron_expression = None
        monitor.timezone = None
        return
    monitor.schedule_type = ScheduleType.CRON.value
    monitor.interval_seconds = None
    monitor.cron_expression = schedule.expression
    monitor.timezone = schedule.timezone


def _deadline_after_schedule_change(monitor: Monitor, now: datetime) -> datetime | None:
    if monitor.status == MonitorStatus.PAUSED.value:
        return None
    grace = monitor.grace_period_seconds
    if monitor.schedule_type == ScheduleType.CRON.value:
        return next_deadline(_cron_schedule(monitor), now, grace)
    if monitor.last_ping_at is None:
        return None
    return interval_deadline(_interval_seconds(monitor), monitor.last_ping_at, grace)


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


async def _require_project(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    found = await session.scalar(
        select(Project.id).where(
            Project.id == project_id,
            Project.workspace_id == workspace_id,
        )
    )
    if found is None:
        raise ProjectNotFound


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


async def _has_open_incident(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
) -> bool:
    found = await session.scalar(
        select(Incident.id).where(
            Incident.workspace_id == workspace_id,
            Incident.monitor_id == monitor_id,
            Incident.resolved_at.is_(None),
        )
    )
    return found is not None


async def _insert_with_unique_token(session: AsyncSession, monitor: Monitor) -> None:
    last_error: IntegrityError | None = None
    for attempt in range(_PING_TOKEN_ATTEMPTS):
        if attempt:
            monitor.ping_token = secrets.token_urlsafe(32)
        try:
            async with session.begin_nested():
                session.add(monitor)
                await session.flush()
            return
        except IntegrityError as exc:
            if monitor in session:
                session.expunge(monitor)
            last_error = exc
            if (
                _constraint_name(exc) != _PING_TOKEN_CONSTRAINT
                or attempt == _PING_TOKEN_ATTEMPTS - 1
            ):
                raise
    if last_error is not None:
        raise last_error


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
    for name in (_PING_TOKEN_CONSTRAINT, _OPEN_INCIDENT):
        if name in text:
            return name
    return None
