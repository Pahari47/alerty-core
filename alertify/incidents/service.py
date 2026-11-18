"""Incident history for one monitor. Reads do not commit."""

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.monitoring import Incident
from alertify.monitors.service import get_monitor
from alertify.reports.schedule import intersection_seconds, month_windows

_LATEST = 20
_ONE_DECIMAL = Decimal("0.1")


@dataclass(frozen=True)
class MonthDowntime:
    """One UTC month: its start, overlapping incidents, and uptime."""

    starts_at: datetime
    incident_count: int
    downtime_seconds: int
    uptime_percent: float


@dataclass(frozen=True)
class IncidentHistory:
    """The two UTC months around the request, plus the latest incidents."""

    current_month: MonthDowntime
    previous_month: MonthDowntime
    incidents: list[Incident]


async def list_incidents(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    now: datetime,
) -> IncidentHistory:
    """Return the downtime summary and the latest 20 incidents, newest first.

    The current month is the UTC month that contains ``now``. The previous
    month is the one before it. An incident counts when its span overlaps
    that month by a positive duration. The span ends at ``resolved_at``, or
    at ``now`` while the incident is open. Downtime is the part inside the
    month, in whole seconds, truncated. The current month stops at ``now``.
    The previous month is the whole month. Uptime divides by the full
    calendar length of that UTC month, so later hours in the current month
    count as up. Zero downtime is 100.0, rounded half up to one decimal.

    A monitor outside the workspace raises the same error as a missing id.
    An open incident has a null ``resolved_at``.
    """
    await get_monitor(session, workspace_id, monitor_id)
    (current_start, current_end), (previous_start, previous_end) = month_windows(now)
    overlapping = list(
        await session.scalars(
            select(Incident).where(
                Incident.workspace_id == workspace_id,
                Incident.monitor_id == monitor_id,
                Incident.started_at < current_end,
                or_(
                    Incident.resolved_at.is_(None),
                    Incident.resolved_at > previous_start,
                ),
            )
        )
    )
    latest = list(
        await session.scalars(
            select(Incident)
            .where(
                Incident.workspace_id == workspace_id,
                Incident.monitor_id == monitor_id,
            )
            .order_by(Incident.started_at.desc(), Incident.id.desc())
            .limit(_LATEST)
        )
    )
    return IncidentHistory(
        current_month=_month(overlapping, now, current_start, current_end),
        previous_month=_month(overlapping, now, previous_start, previous_end),
        incidents=latest,
    )


def _month(
    incidents: list[Incident],
    now: datetime,
    window_start: datetime,
    window_end: datetime,
) -> MonthDowntime:
    count = 0
    seconds = 0
    for incident in incidents:
        ended = incident.resolved_at if incident.resolved_at is not None else now
        overlap, counts = intersection_seconds(
            incident.started_at,
            ended,
            window_start,
            window_end,
        )
        if not counts:
            continue
        count += 1
        seconds += overlap
    return MonthDowntime(
        starts_at=window_start,
        incident_count=count,
        downtime_seconds=seconds,
        uptime_percent=_uptime_percent(seconds, _calendar_seconds(window_start)),
    )


def _calendar_seconds(month_start: datetime) -> int:
    """Whole seconds in the UTC month that starts at ``month_start``."""
    start = month_start.astimezone(timezone.utc)
    if start.month == 12:
        following = datetime(start.year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        following = datetime(start.year, start.month + 1, 1, tzinfo=timezone.utc)
    return int((following - start).total_seconds())


def _uptime_percent(downtime_seconds: int, month_seconds: int) -> float:
    if downtime_seconds <= 0:
        return 100.0
    remaining = month_seconds - downtime_seconds
    percent = (Decimal(remaining) * Decimal(100)) / Decimal(month_seconds)
    return float(percent.quantize(_ONE_DECIMAL, rounding=ROUND_HALF_UP))
