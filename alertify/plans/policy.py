"""The only reader of plan limits.

Creating or rescheduling a monitor, creating a channel, and listing pings
call ``enforce_plan``. Other modules do not query ``plans`` and do not
compare a count, an interval, a channel type, or a timestamp to a limit.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models import Monitor, Plan, Workspace
from alertify.plans.errors import MissingDefaultPlan, PlanLimit


@dataclass(frozen=True)
class MonitorCapacity:
    """Reject a new monitor when the workspace is already at the cap."""


@dataclass(frozen=True)
class ScheduleAllowance:
    """A schedule about to be stored. ``now`` is timezone-aware."""

    schedule: IntervalSchedule | CronSchedule
    now: datetime


@dataclass(frozen=True)
class ChannelAllowance:
    """A channel type about to be inserted."""

    channel_type: str


@dataclass(frozen=True)
class PingHistory:
    """Ask for the oldest ``received_at`` a ping list may include."""

    now: datetime


async def enforce_plan(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    check: MonitorCapacity | ScheduleAllowance | ChannelAllowance | PingHistory,
) -> datetime | None:
    """Apply one plan rule for this workspace.

    Capacity, a schedule, and a channel type raise ``PlanLimit``. Ping history
    returns the cutoff and does not raise for an old row. A missing workspace
    or a missing plan raises.
    """
    if isinstance(check, MonitorCapacity):
        await _enforce_capacity(session, workspace_id)
        return None
    if isinstance(check, ScheduleAllowance):
        await _enforce_schedule(session, workspace_id, check)
        return None
    if isinstance(check, ChannelAllowance):
        await _enforce_channel(session, workspace_id, check)
        return None
    if isinstance(check, PingHistory):
        return await _history_cutoff(session, workspace_id, check)
    raise TypeError("Unknown plan check.")


async def minimum_interval_seconds(session: AsyncSession, workspace_id: uuid.UUID) -> int:
    """Return this workspace plan's minimum interval, in seconds."""
    plan = await _load_plan(session, workspace_id, lock=False)
    return plan.min_interval_seconds


async def default_plan_id(session: AsyncSession) -> uuid.UUID:
    """Return the single default plan. Raise when the catalog has none."""
    plan_id = await session.scalar(select(Plan.id).where(Plan.is_default.is_(True)))
    if plan_id is None:
        raise MissingDefaultPlan()
    return plan_id


async def _enforce_capacity(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    plan = await _load_plan(session, workspace_id, lock=True)
    count = await session.scalar(
        select(func.count()).select_from(Monitor).where(Monitor.workspace_id == workspace_id)
    )
    if int(count or 0) >= plan.max_monitors:
        raise PlanLimit(f"Plan monitor limit is {plan.max_monitors}.")


async def _enforce_schedule(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    check: ScheduleAllowance,
) -> None:
    # Imported here so monitor setup can import this module while it loads.
    from alertify.monitors.schedule import CronSchedule, IntervalSchedule, smallest_cron_gap

    plan = await _load_plan(session, workspace_id, lock=False)
    if isinstance(check.schedule, IntervalSchedule):
        gap = timedelta(seconds=check.schedule.interval_seconds)
    elif isinstance(check.schedule, CronSchedule):
        gap = smallest_cron_gap(check.schedule, check.now)
    else:
        raise TypeError("Schedule must be an interval or a cron expression.")
    if gap < timedelta(seconds=plan.min_interval_seconds):
        raise PlanLimit(f"Plan minimum interval is {plan.min_interval_seconds} seconds.")


async def _enforce_channel(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    check: ChannelAllowance,
) -> None:
    plan = await _load_plan(session, workspace_id, lock=False)
    if check.channel_type not in plan.allowed_channels:
        raise PlanLimit(f"Plan does not allow {check.channel_type} channels.")


async def _history_cutoff(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    check: PingHistory,
) -> datetime:
    moment = _require_aware(check.now)
    plan = await _load_plan(session, workspace_id, lock=False)
    return moment - timedelta(days=plan.history_retention_days)


async def _load_plan(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    lock: bool,
) -> Plan:
    statement = select(Workspace).where(Workspace.id == workspace_id)
    if lock:
        statement = statement.with_for_update()
    workspace = await session.scalar(statement)
    if workspace is None:
        raise PlanLimit("Workspace plan is missing.")
    plan = await session.get(Plan, workspace.plan_id)
    if plan is None:
        raise PlanLimit("Workspace plan is missing.")
    return plan


def _require_aware(moment: datetime) -> datetime:
    if not isinstance(moment, datetime) or moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("now must be timezone-aware UTC")
    return moment
