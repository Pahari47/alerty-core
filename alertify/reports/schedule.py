"""When a workspace report is due, and how incidents sit in the two months.

Instants are UTC. The current period is the only one that can be sent.
"""

from datetime import datetime, timedelta, timezone

from alertify.db.models.enums import ReportCadence

_WEEKLY = ReportCadence.WEEKLY.value
_MONTHLY = ReportCadence.MONTHLY.value


def weekly_period(now: datetime) -> tuple[datetime, str]:
    """Monday 00:00 UTC of the ISO week that contains ``now``, and its key."""
    moment = as_utc(now)
    monday = moment.date() - timedelta(days=moment.weekday())
    due = datetime(monday.year, monday.month, monday.day, tzinfo=timezone.utc)
    iso = due.date().isocalendar()
    return due, f"weekly:{iso.year}-W{iso.week:02d}"


def monthly_period(now: datetime) -> tuple[datetime, str]:
    """00:00 UTC on the 1st of the UTC month that contains ``now``, and its key."""
    moment = as_utc(now)
    due = datetime(moment.year, moment.month, 1, tzinfo=timezone.utc)
    return due, f"monthly:{due.year}-{due.month:02d}"


def due_period_key(report: str, enabled_at: datetime | None, now: datetime) -> str | None:
    """Return the current period key when that period is due, else None.

    The due instant has to be at or before ``now`` and at or after
    ``enabled_at``. A weekly report turned on Tuesday is not due this week,
    because Monday 00:00 is before ``enabled_at``. A monthly report turned
    on the 2nd is not due this month.
    """
    if report not in (_WEEKLY, _MONTHLY) or enabled_at is None:
        return None
    moment = as_utc(now)
    enabled = as_utc(enabled_at)
    due, key = weekly_period(moment) if report == _WEEKLY else monthly_period(moment)
    if due <= moment and enabled <= due:
        return key
    return None


def month_windows(now: datetime) -> tuple[tuple[datetime, datetime], tuple[datetime, datetime]]:
    """Return ``(current, previous)`` half-open UTC windows ending at ``now``.

    Current is ``[first instant of this month, now)``. Previous is
    ``[first instant of the previous month, first instant of this month)``.
    """
    moment = as_utc(now)
    current_start = datetime(moment.year, moment.month, 1, tzinfo=timezone.utc)
    if moment.month == 1:
        previous_start = datetime(moment.year - 1, 12, 1, tzinfo=timezone.utc)
    else:
        previous_start = datetime(moment.year, moment.month - 1, 1, tzinfo=timezone.utc)
    return (current_start, moment), (previous_start, current_start)


def intersection_seconds(
    started_at: datetime,
    ended_at: datetime,
    window_start: datetime,
    window_end: datetime,
) -> tuple[int, bool]:
    """Truncated seconds of a half-open span inside a half-open window.

    The second value is true when the overlap has a positive duration.
    Truncation can still yield 0 seconds. A span that only touches a
    boundary does not count. Time before ``window_start`` is ignored.
    """
    start = as_utc(started_at)
    end = as_utc(ended_at)
    window_begin = as_utc(window_start)
    window_finish = as_utc(window_end)
    overlap_start = start if start > window_begin else window_begin
    overlap_end = end if end < window_finish else window_finish
    if overlap_end <= overlap_start:
        return 0, False
    return int((overlap_end - overlap_start).total_seconds()), True


def as_utc(moment: datetime) -> datetime:
    """Return ``moment`` in UTC. Naive values are rejected."""
    if not isinstance(moment, datetime) or moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return moment.astimezone(timezone.utc)
