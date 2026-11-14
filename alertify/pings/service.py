"""Record a heartbeat ping and apply the status rule for its kind.

Flushes and does not commit. The caller owns the transaction.
"""

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.enums import EventType, MonitorStatus, PingKind, ScheduleType
from alertify.db.models.monitoring import Incident, Monitor, Ping
from alertify.monitors import (
    CronSchedule,
    change_monitor_status,
    interval_deadline,
    next_deadline,
)
from alertify.pings.errors import PingNotFound

_OPEN_INCIDENT = "uq_incidents_one_open"
_ACTIVE = (
    MonitorStatus.NEW.value,
    MonitorStatus.UP.value,
    MonitorStatus.DOWN.value,
)


async def record_ping(
    session: AsyncSession,
    token: str,
    kind: PingKind,
    now: datetime,
) -> Monitor:
    """Insert one ping for this token and apply the single matching rule.

    The token is the credential. It is not logged and it is not scoped by workspace.
    """
    moment = _require_aware(now)
    ping_kind = _require_kind(kind)
    monitor = await _lock_by_token(session, token)
    session.add(
        Ping(
            workspace_id=monitor.workspace_id,
            monitor_id=monitor.id,
            kind=ping_kind.value,
            received_at=moment,
        )
    )
    if monitor.status == MonitorStatus.PAUSED.value:
        await _apply_paused(session, monitor, ping_kind, moment)
    elif ping_kind == PingKind.SUCCESS:
        await _apply_success(session, monitor, moment)
    elif ping_kind == PingKind.START:
        await _apply_start(session, monitor, moment)
    else:
        await _apply_fail(session, monitor, moment)
    return monitor


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware UTC")
    return now


def _require_kind(kind: PingKind) -> PingKind:
    try:
        return PingKind(kind)
    except ValueError as exc:
        raise ValueError("Ping kind must be success, start, or fail.") from exc


async def _lock_by_token(session: AsyncSession, token: str) -> Monitor:
    statement = select(Monitor).where(Monitor.ping_token == token).with_for_update()
    monitor = await session.scalar(statement)
    if monitor is None:
        raise PingNotFound
    return monitor


async def _apply_paused(
    session: AsyncSession,
    monitor: Monitor,
    kind: PingKind,
    now: datetime,
) -> None:
    if kind == PingKind.SUCCESS:
        monitor.last_ping_at = now
    await session.flush()


async def _apply_success(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    monitor.last_ping_at = now
    monitor.next_expected_at = _deadline_after_success(monitor, now)
    status = monitor.status
    if status == MonitorStatus.UP.value:
        await session.flush()
        return
    if status == MonitorStatus.DOWN.value:
        await _resolve_open_incident(session, monitor, now)
        await change_monitor_status(
            session,
            monitor,
            MonitorStatus.UP.value,
            event_type=EventType.MONITOR_RECOVERED.value,
            now=now,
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
        now=now,
        payload={},
        processed=True,
    )


async def _apply_start(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    if monitor.status not in _ACTIVE:
        raise ValueError(f"Unexpected monitor status: {monitor.status}")
    # Grace is a real duration on the UTC timeline for interval and cron.
    monitor.next_expected_at = now + timedelta(seconds=monitor.grace_period_seconds)
    await session.flush()


async def _apply_fail(session: AsyncSession, monitor: Monitor, now: datetime) -> None:
    if monitor.status == MonitorStatus.DOWN.value:
        await session.flush()
        return
    if monitor.status not in (MonitorStatus.NEW.value, MonitorStatus.UP.value):
        raise ValueError(f"Unexpected monitor status: {monitor.status}")
    previous = monitor.status
    monitor.next_expected_at = None
    await session.flush()
    await _open_incident(session, monitor, now)
    await change_monitor_status(
        session,
        monitor,
        MonitorStatus.DOWN.value,
        event_type=EventType.MONITOR_DOWN.value,
        now=now,
        payload={"from_status": previous},
        processed=False,
    )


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
