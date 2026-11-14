"""Pure monitor schedule parsing and deadlines. No database."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from alertify.monitors import (
    CronSchedule,
    IntervalSchedule,
    ScheduleError,
    interval_deadline,
    next_deadline,
    parse_schedule,
    validate_grace,
)

UTC = timezone.utc


@pytest.mark.parametrize(
    "value",
    [
        pytest.param({"type": "interval", "every": 0, "unit": "minutes"}, id="every-0"),
        pytest.param({"type": "interval", "every": -1, "unit": "minutes"}, id="every-negative"),
        pytest.param({"type": "interval", "every": True, "unit": "minutes"}, id="every-bool"),
        pytest.param({"type": "interval", "every": 1.5, "unit": "minutes"}, id="every-float"),
        pytest.param({"type": "interval", "every": "30", "unit": "minutes"}, id="every-string"),
        pytest.param({"type": "interval", "every": 1, "unit": "days"}, id="unit-days"),
        pytest.param({"type": "interval", "every": 800, "unit": "hours"}, id="800-hours"),
        pytest.param({"type": "interval", "every": 30}, id="missing-unit"),
        pytest.param({"every": 30, "unit": "minutes"}, id="missing-type"),
        pytest.param({"type": "uptime", "every": 30, "unit": "minutes"}, id="unknown-type"),
        pytest.param(
            {"type": "interval", "every": 30, "unit": "minutes", "timezone": "UTC"},
            id="extra-field",
        ),
        pytest.param("interval", id="not-an-object"),
        pytest.param({"type": "cron", "expression": "", "timezone": "UTC"}, id="blank-cron"),
        pytest.param(
            {"type": "cron", "expression": "not a cron", "timezone": "UTC"},
            id="not-a-cron",
        ),
        pytest.param(
            {"type": "cron", "expression": "60 * * * *", "timezone": "UTC"},
            id="minute-60",
        ),
        pytest.param(
            {"type": "cron", "expression": "* 24 * * *", "timezone": "UTC"},
            id="hour-24",
        ),
        pytest.param(
            {"type": "cron", "expression": "* * * * * *", "timezone": "UTC"},
            id="six-fields",
        ),
        pytest.param({"type": "cron", "expression": "@daily", "timezone": "UTC"}, id="macro-daily"),
        pytest.param(
            {"type": "cron", "expression": "@hourly", "timezone": "UTC"},
            id="macro-hourly",
        ),
        pytest.param(
            {"type": "cron", "expression": "0 * * * *", "timezone": "Mars/Phobos"},
            id="timezone-mars",
        ),
        pytest.param(
            {"type": "cron", "expression": "0 * * * *", "timezone": "america/new_york"},
            id="timezone-lowercase",
        ),
        pytest.param(
            {"type": "cron", "expression": "0 * * * *", "timezone": ""},
            id="timezone-blank",
        ),
        pytest.param({"type": "cron", "expression": "0 * * * *"}, id="missing-timezone"),
    ],
)
def test_parse_schedule_rejects(value: object) -> None:
    with pytest.raises(ScheduleError):
        parse_schedule(value)


@pytest.mark.parametrize("value", [-1, 604801, True, 1.0, "0"])
def test_validate_grace_rejects(value: object) -> None:
    with pytest.raises(ScheduleError):
        validate_grace(value)


def test_validate_grace_accepts_zero_through_seven_days() -> None:
    assert validate_grace(0) == 0
    assert validate_grace(604800) == 604800


def test_interval_schedule_waits_for_the_first_ping() -> None:
    half_hour = parse_schedule({"type": "interval", "every": 30, "unit": "minutes"})
    two_hours = parse_schedule({"type": "interval", "every": 2, "unit": "hours"})
    assert half_hour == IntervalSchedule(every=30, unit="minutes", interval_seconds=1800)
    assert two_hours == IntervalSchedule(every=2, unit="hours", interval_seconds=7200)
    now = datetime(2026, 1, 15, 10, 7, tzinfo=UTC)
    assert next_deadline(half_hour, now, 0) is None
    assert next_deadline(two_hours, now, 90) is None


def test_next_deadline_rejects_naive_now() -> None:
    schedule = parse_schedule(
        {"type": "cron", "expression": "*/15 * * * *", "timezone": "UTC"}
    )
    with pytest.raises(ScheduleError):
        next_deadline(schedule, datetime(2026, 1, 15, 10, 7), 0)


def test_next_deadline_rejects_bad_grace_for_an_interval() -> None:
    schedule = parse_schedule({"type": "interval", "every": 30, "unit": "minutes"})
    now = datetime(2026, 1, 15, 10, 7, tzinfo=UTC)
    with pytest.raises(ScheduleError):
        next_deadline(schedule, now, -1)


def test_cron_collapses_spaces_and_strips_timezone() -> None:
    schedule = parse_schedule(
        {
            "type": "cron",
            "expression": "  */15   *  *   * *  ",
            "timezone": "  UTC  ",
        }
    )
    assert schedule == CronSchedule(expression="*/15 * * * *", timezone="UTC")


def test_quarter_hour_deadlines_in_utc() -> None:
    schedule = parse_schedule(
        {"type": "cron", "expression": "*/15 * * * *", "timezone": "UTC"}
    )
    at_1007 = datetime(2026, 1, 15, 10, 7, tzinfo=UTC)
    at_1015 = datetime(2026, 1, 15, 10, 15, tzinfo=UTC)
    on_the_quarter = next_deadline(schedule, at_1007, 0)
    strictly_after = next_deadline(schedule, at_1015, 0)
    with_grace = next_deadline(schedule, at_1007, 90)
    assert on_the_quarter == datetime(2026, 1, 15, 10, 15, tzinfo=UTC)
    assert strictly_after == datetime(2026, 1, 15, 10, 30, tzinfo=UTC)
    assert with_grace == datetime(2026, 1, 15, 10, 16, 30, tzinfo=UTC)
    assert on_the_quarter is not None and on_the_quarter.tzinfo is UTC
    assert with_grace is not None and with_grace.tzinfo is UTC


def test_weekday_morning_deadline_includes_grace() -> None:
    # 2026-03-13 14:00 UTC is Friday 10:00 EDT. The next weekday 09:00 is
    # Monday 2026-03-16 09:00 EDT, which is 13:00 UTC. Five minutes of grace
    # makes 13:05 UTC.
    schedule = parse_schedule(
        {"type": "cron", "expression": "0 9 * * 1-5", "timezone": "America/New_York"}
    )
    now = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    deadline = next_deadline(schedule, now, 300)
    assert deadline == datetime(2026, 3, 16, 13, 5, tzinfo=UTC)
    assert deadline is not None and deadline.tzinfo is UTC


def test_spring_forward_pins_croniter_utc_result() -> None:
    # 2026-03-08 02:30 does not exist in America/New_York. Clocks jump from
    # 02:00 EST to 03:00 EDT. The next civil time that is actually 02:30 is
    # 2026-03-09 02:30 EDT, which is 06:30 UTC.
    # croniter does not return the missing 02:30. It walks the gap and returns
    # 2026-03-08 03:00:00-04:00 (03:00 EDT), which is 07:00 UTC. 03:00 is not
    # minute 30 of hour 2. Pin that instant instead of substituting 06:30.
    schedule = parse_schedule(
        {"type": "cron", "expression": "30 2 * * *", "timezone": "America/New_York"}
    )
    now = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)
    deadline = next_deadline(schedule, now, 0)
    assert deadline == datetime(2026, 3, 8, 7, 0, tzinfo=UTC)
    assert deadline is not None and deadline.tzinfo is UTC


def test_fall_back_uses_the_first_0130() -> None:
    # 2026-11-01 01:30 America/New_York happens twice. The first is 01:30 EDT
    # (UTC-4), which is 05:30 UTC. croniter returns that occurrence. The
    # second 01:30 EST would be 06:30 UTC. Hand check and croniter agree.
    schedule = parse_schedule(
        {"type": "cron", "expression": "30 1 * * *", "timezone": "America/New_York"}
    )
    now = datetime(2026, 11, 1, 4, 0, tzinfo=UTC)
    deadline = next_deadline(schedule, now, 0)
    assert deadline == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert deadline is not None and deadline.tzinfo is UTC


def test_interval_deadline_adds_interval_and_grace() -> None:
    origin = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    deadline = interval_deadline(1800, origin, 300)
    assert deadline == datetime(2026, 1, 15, 10, 35, tzinfo=UTC)
    assert deadline.tzinfo is UTC


def test_interval_deadline_rejects_bad_inputs() -> None:
    origin = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    naive = datetime(2026, 1, 15, 10, 0)
    with pytest.raises(ScheduleError):
        interval_deadline(1800, naive, 300)
    with pytest.raises(ScheduleError):
        interval_deadline(59, origin, 0)
    with pytest.raises(ScheduleError):
        interval_deadline(2_592_001, origin, 0)
    with pytest.raises(ScheduleError):
        interval_deadline(True, origin, 0)  # type: ignore[arg-type]
    with pytest.raises(ScheduleError):
        interval_deadline(1800, origin, True)  # type: ignore[arg-type]
    with pytest.raises(ScheduleError):
        interval_deadline(1800, origin, 604801)
