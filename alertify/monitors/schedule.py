"""Heartbeat schedules and the deadlines they imply.

Pure rules. This module does not open a session or import a service.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from croniter import croniter

# Same numeric bounds as the monitors schedule_shape and grace checks.
_MIN_INTERVAL_SECONDS = 60
_MAX_INTERVAL_SECONDS = 2_592_000
_MAX_GRACE_SECONDS = 604_800
_SECONDS_PER_MINUTE = 60
_SECONDS_PER_HOUR = 3600
_CRON_FIELD_COUNT = 5
_CRON_GAP_RUNS = 8

_INTERVAL_KEYS = {"type", "every", "unit"}
_CRON_KEYS = {"type", "expression", "timezone"}


class ScheduleError(Exception):
    """A schedule or grace value an API can reject. The message names no secret."""


@dataclass(frozen=True)
class IntervalSchedule:
    """A fixed gap. The clock starts at the first ping, so there is no deadline yet."""

    every: int
    unit: Literal["minutes", "hours"]
    interval_seconds: int


@dataclass(frozen=True)
class CronSchedule:
    """A five-field cron expression evaluated in an IANA timezone."""

    expression: str
    timezone: str


def parse_schedule(value: object) -> IntervalSchedule | CronSchedule:
    """Parse an interval or cron schedule object."""
    if not isinstance(value, dict):
        raise ScheduleError("Schedule must be an object with a type of interval or cron.")
    schedule_type = value.get("type")
    if schedule_type == "interval":
        return _parse_interval(value)
    if schedule_type == "cron":
        return _parse_cron(value)
    raise ScheduleError("Schedule type must be interval or cron.")


def validate_grace(value: object) -> int:
    """Return grace seconds. Allowed range is 0 through 7 days. Booleans are rejected."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ScheduleError("Grace period must be a whole number of seconds.")
    if value < 0 or value > _MAX_GRACE_SECONDS:
        raise ScheduleError("Grace period must be between 0 and 604800 seconds.")
    return value


def next_deadline(
    schedule: IntervalSchedule | CronSchedule,
    now: datetime,
    grace_seconds: int,
) -> datetime | None:
    """Return the next cron deadline in UTC, or None for an interval schedule.

    An interval has no deadline until a ping supplies the origin. Grace is a
    fixed number of seconds on the UTC timeline, not a civil-time adjustment.
    """
    aware_now = _require_aware(now, "now")
    grace = validate_grace(grace_seconds)
    if isinstance(schedule, IntervalSchedule):
        return None
    if not isinstance(schedule, CronSchedule):
        raise ScheduleError("Schedule must be an interval or a cron expression.")

    zone = _zone_for(schedule.timezone)
    local_now = aware_now.astimezone(zone)
    try:
        match = croniter(schedule.expression, local_now).get_next(datetime)
    except Exception as exc:
        raise ScheduleError("Cron expression is invalid.") from exc
    if match.tzinfo is None or match.utcoffset() is None:
        match = match.replace(tzinfo=zone)
    # croniter chooses the next civil match, including its daylight-saving
    # result. Do not move that match to a different wall time.
    # Add grace after converting to UTC. datetime + timedelta edits the wall
    # clock, which would skip or repeat time across a DST transition.
    return match.astimezone(timezone.utc) + timedelta(seconds=grace)


def smallest_cron_gap(schedule: CronSchedule, now: datetime) -> timedelta:
    """Return the smallest elapsed gap between the next eight runs.

    Gaps are real UTC durations, so a daylight-saving jump is the time that
    actually passes. The caller compares the gap with the plan minimum.
    """
    aware_now = _require_aware(now, "now")
    if not isinstance(schedule, CronSchedule):
        raise ScheduleError("Schedule must be a cron expression.")
    zone = _zone_for(schedule.timezone)
    local_now = aware_now.astimezone(zone)
    try:
        iterator = croniter(schedule.expression, local_now)
    except Exception as exc:
        raise ScheduleError("Cron expression is invalid.") from exc
    instants: list[datetime] = []
    for _ in range(_CRON_GAP_RUNS):
        try:
            match = iterator.get_next(datetime)
        except Exception as exc:
            raise ScheduleError("Cron expression is invalid.") from exc
        if match.tzinfo is None or match.utcoffset() is None:
            match = match.replace(tzinfo=zone)
        # Copy into UTC before the next iteration. croniter may reuse
        # the datetime it returns.
        instants.append(match.astimezone(timezone.utc))
    gaps = [instants[index + 1] - instants[index] for index in range(len(instants) - 1)]
    if not gaps:
        raise ScheduleError("Cron expression is invalid.")
    return min(gaps)


def interval_of_seconds(seconds: int) -> IntervalSchedule:
    """An interval stored as whole seconds.

    ``every`` and ``unit`` mirror the API when the length is a whole number of
    minutes or hours. The stored value is ``interval_seconds``.
    """
    stored = _require_interval_seconds(seconds)
    if stored % _SECONDS_PER_HOUR == 0:
        return IntervalSchedule(
            every=stored // _SECONDS_PER_HOUR,
            unit="hours",
            interval_seconds=stored,
        )
    return IntervalSchedule(
        every=max(1, stored // _SECONDS_PER_MINUTE),
        unit="minutes",
        interval_seconds=stored,
    )


def interval_deadline(interval_seconds: int, origin: datetime, grace_seconds: int) -> datetime:
    """Return origin plus the interval and grace, as a UTC instant.

    Used for a later ping and for resume. Both durations are real seconds.
    """
    start = _require_aware(origin, "origin")
    seconds = _require_interval_seconds(interval_seconds)
    grace = validate_grace(grace_seconds)
    return start.astimezone(timezone.utc) + timedelta(seconds=seconds + grace)


def _parse_interval(value: dict[str, object]) -> IntervalSchedule:
    _reject_extra_keys(value, _INTERVAL_KEYS)
    if "every" not in value or "unit" not in value:
        raise ScheduleError("Interval schedule requires every and unit.")
    every = value["every"]
    unit = value["unit"]
    if isinstance(every, bool) or not isinstance(every, int) or every < 1:
        raise ScheduleError("Interval every must be a whole number of at least 1.")
    if unit == "minutes":
        seconds = _require_interval_seconds(every * _SECONDS_PER_MINUTE)
        return IntervalSchedule(every=every, unit="minutes", interval_seconds=seconds)
    if unit == "hours":
        seconds = _require_interval_seconds(every * _SECONDS_PER_HOUR)
        return IntervalSchedule(every=every, unit="hours", interval_seconds=seconds)
    raise ScheduleError("Interval unit must be minutes or hours.")


def _parse_cron(value: dict[str, object]) -> CronSchedule:
    _reject_extra_keys(value, _CRON_KEYS)
    if "expression" not in value or "timezone" not in value:
        raise ScheduleError("Cron schedule requires expression and timezone.")
    expression = _normalize_cron_expression(value["expression"])
    timezone_name = _normalize_timezone(value["timezone"])
    _require_valid_cron(expression)
    return CronSchedule(expression=expression, timezone=timezone_name)


def _reject_extra_keys(value: dict[str, object], allowed: set[str]) -> None:
    if not set(value).issubset(allowed):
        raise ScheduleError("Schedule contains an unexpected field.")


def _normalize_cron_expression(expression: object) -> str:
    if not isinstance(expression, str):
        raise ScheduleError("Cron expression must be a string of five fields.")
    stripped = expression.strip()
    if not stripped:
        raise ScheduleError("Cron expression must contain exactly five fields.")
    if stripped.startswith("@"):
        raise ScheduleError("Cron macros are not supported.")
    fields = stripped.split()
    if len(fields) != _CRON_FIELD_COUNT:
        raise ScheduleError("Cron expression must contain exactly five fields.")
    return " ".join(fields)


def _normalize_timezone(value: object) -> str:
    if not isinstance(value, str):
        raise ScheduleError("Timezone must be an IANA name.")
    name = value.strip()
    if name not in available_timezones():
        raise ScheduleError("Timezone must be an IANA name.")
    return name


def _require_valid_cron(expression: str) -> None:
    try:
        croniter(expression)
    except Exception as exc:
        raise ScheduleError("Cron expression is invalid.") from exc


def _require_interval_seconds(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ScheduleError("Interval must be a whole number of seconds.")
    if value < _MIN_INTERVAL_SECONDS or value > _MAX_INTERVAL_SECONDS:
        raise ScheduleError("Interval must be from 1 minute through 30 days.")
    return value


def _require_aware(moment: object, name: str) -> datetime:
    if not isinstance(moment, datetime) or moment.tzinfo is None or moment.utcoffset() is None:
        raise ScheduleError(f"{name} must be timezone-aware.")
    return moment


def _zone_for(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ScheduleError("Timezone must be an IANA name.") from exc
