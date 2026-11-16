"""Workspace report and down-reminder cadence. Flushes and does not commit."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.enums import ReminderCadence, ReportCadence
from alertify.db.models.identity import Workspace

_CADENCES = {cadence.value for cadence in ReportCadence}
_REMINDERS = {cadence.value for cadence in ReminderCadence}


async def update_report(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    report: str,
    now: datetime,
) -> Workspace:
    """Set the report cadence for this workspace.

    The same value leaves ``report_enabled_at`` where it is. Changing to
    weekly or monthly, including a switch between them, sets
    ``report_enabled_at`` to ``now``. Changing to off leaves
    ``report_enabled_at`` and ``report_sent_period`` unchanged.
    """
    if report not in _CADENCES:
        raise ValueError("report must be off, weekly, or monthly")
    moment = _as_utc(now)
    workspace = await session.scalar(
        select(Workspace)
        .where(Workspace.id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if workspace is None:
        raise LookupError("workspace is missing")
    if workspace.report == report:
        await session.flush()
        return workspace
    workspace.report = report
    if report != ReportCadence.OFF.value:
        workspace.report_enabled_at = moment
    await session.flush()
    return workspace


async def update_reminder(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    reminder: str,
    now: datetime,
) -> Workspace:
    """Set the down-reminder cadence for this workspace.

    The same value leaves ``reminder_enabled_at`` where it is. Changing to
    hourly or daily, including a switch between them, sets
    ``reminder_enabled_at`` to ``now``. Changing to off leaves
    ``reminder_enabled_at`` and ``reminder_sent_at`` unchanged.
    """
    if reminder not in _REMINDERS:
        raise ValueError("reminder must be off, hourly, or daily")
    moment = _as_utc(now)
    workspace = await session.scalar(
        select(Workspace)
        .where(Workspace.id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if workspace is None:
        raise LookupError("workspace is missing")
    if workspace.reminder == reminder:
        await session.flush()
        return workspace
    workspace.reminder = reminder
    if reminder != ReminderCadence.OFF.value:
        workspace.reminder_enabled_at = moment
    await session.flush()
    return workspace


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return moment.astimezone(timezone.utc)
