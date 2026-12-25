"""Claim one overdue heartbeat monitor and mark it down.

Flushes and does not commit. The caller owns the transaction.
"""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.enums import MonitorStatus
from alertify.db.models.monitoring import Monitor
from alertify.monitors.status import mark_missed

_DUE = (MonitorStatus.NEW.value, MonitorStatus.UP.value)


async def mark_one_overdue(session: AsyncSession, now: datetime) -> Monitor | None:
    """Lock at most one due monitor and mark it down.

    A null deadline does not match. Returns the monitor, or None when nothing
    is due. Does not commit, insert a ping, or sleep.
    """
    moment = _require_aware(now)
    monitor = await session.scalar(
        select(Monitor)
        .where(
            Monitor.status.in_(_DUE),
            Monitor.next_expected_at.is_not(None),
            Monitor.next_expected_at <= moment,
        )
        .order_by(Monitor.next_expected_at, Monitor.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if monitor is None:
        return None
    deadline = monitor.next_expected_at
    if monitor.status not in _DUE or deadline is None or deadline > moment:
        return None
    await mark_missed(session, monitor, moment)
    return monitor


async def mark_if_due(
    session: AsyncSession,
    monitor_id: uuid.UUID,
    now: datetime,
) -> tuple[Monitor | None, bool]:
    """Lock one monitor by id and mark it down when it is still due.

    Returns ``(None, False)`` when the row is gone. Returns ``(monitor, False)``
    when the row is present but not due. Returns ``(monitor, True)`` after
    ``mark_missed``. Does not commit.
    """
    moment = _require_aware(now)
    monitor = await session.scalar(
        select(Monitor)
        .where(Monitor.id == monitor_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if monitor is None:
        return None, False
    deadline = monitor.next_expected_at
    if monitor.status not in _DUE or deadline is None or deadline > moment:
        return monitor, False
    await mark_missed(session, monitor, moment)
    return monitor, True


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now
