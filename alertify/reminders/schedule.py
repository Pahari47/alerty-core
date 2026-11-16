"""When a down reminder is due. Instants are UTC. Intervals are exact."""

from datetime import datetime, timedelta

from alertify.db.models.enums import ReminderCadence
from alertify.reports.schedule import as_utc

_HOURLY = timedelta(hours=1)
_DAILY = timedelta(hours=24)

_INTERVALS = {
    ReminderCadence.HOURLY.value: _HOURLY,
    ReminderCadence.DAILY.value: _DAILY,
}


def interval_for(reminder: str) -> timedelta | None:
    """One hour, 24 hours, or None when the reminder is off or unknown."""
    return _INTERVALS.get(reminder)


def whole_seconds(started_at: datetime, now: datetime) -> int:
    """Whole seconds from ``started_at`` to ``now``, dropping any fraction."""
    return int((as_utc(now) - as_utc(started_at)).total_seconds())


def anchor(
    enabled_at: datetime,
    sent_at: datetime | None,
    earliest_started_at: datetime,
) -> datetime:
    """Latest of the enable time, the last send, and the earliest outage."""
    points = [as_utc(enabled_at), as_utc(earliest_started_at)]
    if sent_at is not None:
        points.append(as_utc(sent_at))
    return max(points)


def is_due(
    reminder: str,
    enabled_at: datetime | None,
    sent_at: datetime | None,
    earliest_started_at: datetime | None,
    now: datetime,
) -> bool:
    """True when the cadence is on, a monitor is listed, and the interval has elapsed.

    The anchor is the latest of ``enabled_at``, ``sent_at`` when one has been
    sent, and the earliest listed ``started_at``. Turning the reminder on
    waits one full interval. A new outage waits one full interval from its
    ``started_at``. After a send, the next one waits one full interval from
    ``sent_at``.
    """
    span = interval_for(reminder)
    if span is None or enabled_at is None or earliest_started_at is None:
        return False
    moment = as_utc(now)
    return moment >= anchor(enabled_at, sent_at, earliest_started_at) + span
