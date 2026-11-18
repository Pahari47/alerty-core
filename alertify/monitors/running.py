"""Derived ``running`` label for monitor reads.

``running`` is not stored. It is true only when the status is new, up, or
down, the latest start ping is still open, and ``now`` is strictly before
that start's ``received_at`` plus ``grace_period_seconds``.

The latest start is the greatest ``received_at``, then the greatest id. A
newer start replaces an older one. That start is closed by the first later
success or fail that has the same run id (null matches null), a success with
no run id, or any fail. A success with a different non-null run id does not
close it. A log or an ignored ping does not close it.

The comparison uses the start ping, not ``next_expected_at``. A paused
monitor is never running. This read does not change status, incidents, or
events. One statement covers every monitor passed in.
"""

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.enums import MonitorStatus, PingKind
from alertify.db.models.monitoring import Monitor, Ping

_ACTIVE = (
    MonitorStatus.NEW.value,
    MonitorStatus.UP.value,
    MonitorStatus.DOWN.value,
)


async def running_by_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitors: Sequence[Monitor],
    now: datetime,
) -> dict[uuid.UUID, bool]:
    """Return ``running`` for each monitor, keyed by id.

    Monitors outside ``workspace_id``, and paused monitors, are false. ``now``
    must be timezone-aware. The ping read is filtered by ``workspace_id``.
    """
    moment = _require_aware(now)
    result = {monitor.id: False for monitor in monitors}
    eligible = {
        monitor.id: monitor
        for monitor in monitors
        if monitor.workspace_id == workspace_id and monitor.status in _ACTIVE
    }
    if not eligible:
        return result

    for monitor_id, received_at, closed in await session.execute(
        _open_start_statement(workspace_id, list(eligible))
    ):
        monitor = eligible.get(monitor_id)
        if monitor is None or closed or not isinstance(received_at, datetime):
            continue
        if moment < received_at + timedelta(seconds=monitor.grace_period_seconds):
            result[monitor_id] = True
    return result


def _open_start_statement(workspace_id: uuid.UUID, monitor_ids: list[uuid.UUID]):
    """One row per monitor: the latest start, and whether a later ping closed it."""
    starts = (
        select(
            Ping.monitor_id.label("monitor_id"),
            Ping.id.label("start_id"),
            Ping.received_at.label("received_at"),
            Ping.rid.label("rid"),
        )
        .where(
            Ping.workspace_id == workspace_id,
            Ping.monitor_id.in_(monitor_ids),
            Ping.kind == PingKind.START.value,
        )
        .ext(distinct_on(Ping.monitor_id))
        .order_by(Ping.monitor_id, Ping.received_at.desc(), Ping.id.desc())
        .subquery("latest_starts")
    )
    later = or_(
        Ping.received_at > starts.c.received_at,
        and_(Ping.received_at == starts.c.received_at, Ping.id > starts.c.start_id),
    )
    # Null matches null. A success with no rid closes a start that has one.
    # Any fail closes it. A different non-null success rid does not.
    # A log or an ignored ping does not.
    same_run = Ping.rid.is_not_distinct_from(starts.c.rid)
    closes = or_(
        Ping.kind == PingKind.FAIL.value,
        and_(
            Ping.kind == PingKind.SUCCESS.value,
            or_(Ping.rid.is_(None), same_run),
        ),
    )
    closed = (
        select(Ping.id)
        .where(
            Ping.workspace_id == workspace_id,
            Ping.monitor_id == starts.c.monitor_id,
            later,
            closes,
        )
        .exists()
    )
    return select(
        starts.c.monitor_id,
        starts.c.received_at,
        closed.label("is_closed"),
    )


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now
