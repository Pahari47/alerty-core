"""Every row of the monitor status transition table."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import signup
from alertify.db.models.delivery import Event, Notification
from alertify.db.models.monitoring import Incident, Monitor
from alertify.db.session import session_factory
from alertify.monitors import create_monitor
from alertify.monitors.errors import MonitorConflict
from alertify.monitors.status import (
    mark_failed,
    mark_missed,
    mark_paused,
    mark_resumed,
    mark_started,
    mark_succeeded,
)

UTC = timezone.utc
_PASSWORD = "correct-horse"
_NOW = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
_LATER = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_CRON = {"type": "cron", "expression": "0 9 * * 1-5", "timezone": "America/New_York"}
_DEADLINE = datetime(2026, 3, 13, 14, 35, tzinfo=UTC)
_LATER_DEADLINE = datetime(2026, 3, 13, 15, 35, tzinfo=UTC)
_GRACE_DEADLINE = datetime(2026, 3, 13, 14, 5, tzinfo=UTC)
_CRON_DEADLINE = datetime(2026, 3, 16, 13, 5, tzinfo=UTC)


async def _create(
    session: AsyncSession,
    email: str,
    *,
    schedule: object | None = None,
) -> Monitor:
    created = await signup(session, "Ada", email, _PASSWORD)
    return await create_monitor(
        session,
        created.workspace.id,
        name="Nightly backup",
        grace_period_seconds=300,
        project_id=None,
        tags=[],
        schedule=_INTERVAL if schedule is None else schedule,
        now=_NOW,
    )


async def _finish(session: AsyncSession, monitor: Monitor) -> uuid.UUID:
    monitor_id = monitor.id
    await session.commit()
    return monitor_id


async def _stored(monitor_id: uuid.UUID) -> Monitor:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        return monitor


async def _events(monitor_id: uuid.UUID) -> list[tuple[str, dict[str, object], bool]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Event)
                .where(Event.monitor_id == monitor_id)
                .order_by(Event.created_at, Event.id)
            )
        ).all()
        found = [(row.type, dict(row.payload), row.processed_at is not None) for row in rows]
        return sorted(found, key=lambda event: event[0])


async def _incidents(monitor_id: uuid.UUID) -> list[tuple[datetime, datetime | None]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Incident)
                .where(Incident.monitor_id == monitor_id)
                .order_by(Incident.started_at, Incident.id)
            )
        ).all()
        return [(row.started_at, row.resolved_at) for row in rows]


async def _notifications() -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(Notification)) or 0)


async def test_create_is_new_with_no_event() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-create@example.com")
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "new"
    assert stored.last_ping_at is None
    assert stored.next_expected_at is None
    assert await _events(monitor_id) == []
    assert await _incidents(monitor_id) == []
    assert await _notifications() == 0


async def test_success_from_new_sets_deadline_and_processed_ping() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-success-new@example.com")
        await mark_succeeded(session, monitor, _NOW)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "up"
    assert stored.last_ping_at == _NOW
    assert stored.next_expected_at == _DEADLINE
    assert await _events(monitor_id) == [("ping.received", {}, True)]
    assert await _incidents(monitor_id) == []


async def test_success_from_up_moves_deadline_without_an_event() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-success-up@example.com")
        await mark_succeeded(session, monitor, _NOW)
        await mark_succeeded(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "up"
    assert stored.last_ping_at == _LATER
    assert stored.next_expected_at == _LATER_DEADLINE
    assert await _events(monitor_id) == [("ping.received", {}, True)]


async def test_success_from_down_closes_the_incident() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-success-down@example.com")
        await mark_failed(session, monitor, _NOW)
        await mark_succeeded(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "up"
    assert stored.last_ping_at == _LATER
    assert stored.next_expected_at == _LATER_DEADLINE
    assert await _incidents(monitor_id) == [(_NOW, _LATER)]
    assert await _events(monitor_id) == [
        ("monitor.down", {"from_status": "new"}, False),
        ("monitor.recovered", {"from_status": "down"}, False),
    ]


async def test_success_from_paused_records_the_ping_only() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-success-paused@example.com")
        await mark_paused(session, monitor, _NOW)
        await mark_succeeded(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "paused"
    assert stored.last_ping_at == _LATER
    assert stored.next_expected_at is None
    assert await _events(monitor_id) == [("monitor.paused", {"from_status": "new"}, True)]
    assert await _incidents(monitor_id) == []


async def test_cron_success_uses_the_weekday_deadline() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-cron@example.com", schedule=_CRON)
        await mark_succeeded(session, monitor, _NOW)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "up"
    assert stored.next_expected_at == _CRON_DEADLINE


@pytest.mark.parametrize("start_down", [False, True])
async def test_start_from_up_or_down_arms_grace_without_an_event(start_down: bool) -> None:
    email = "status-start-down@example.com" if start_down else "status-start-up@example.com"
    async with session_factory() as session:
        monitor = await _create(session, email)
        await mark_succeeded(session, monitor, _NOW)
        if start_down:
            await mark_failed(session, monitor, _NOW)
        await mark_started(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == ("down" if start_down else "up")
    assert stored.last_ping_at == _NOW
    assert stored.next_expected_at == datetime(2026, 3, 13, 15, 5, tzinfo=UTC)


async def test_start_from_new_arms_grace() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-start-new@example.com", schedule=_CRON)
        await mark_started(session, monitor, _NOW)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "new"
    assert stored.last_ping_at is None
    assert stored.next_expected_at == _GRACE_DEADLINE
    assert await _events(monitor_id) == []


async def test_start_from_paused_leaves_the_deadline_empty() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-start-paused@example.com")
        await mark_paused(session, monitor, _NOW)
        await mark_started(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "paused"
    assert stored.last_ping_at is None
    assert stored.next_expected_at is None


@pytest.mark.parametrize("source", ["new", "up"])
async def test_fail_from_new_or_up_opens_one_incident(source: str) -> None:
    async with session_factory() as session:
        monitor = await _create(session, f"status-fail-{source}@example.com")
        if source == "up":
            await mark_succeeded(session, monitor, _NOW)
        await mark_failed(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "down"
    assert stored.next_expected_at is None
    assert await _incidents(monitor_id) == [(_LATER, None)]
    expected = [("monitor.down", {"from_status": source}, False)]
    if source == "up":
        expected.append(("ping.received", {}, True))
    assert await _events(monitor_id) == expected
    assert await _notifications() == 0


async def test_fail_from_down_does_not_open_a_second_incident() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-fail-again@example.com")
        await mark_failed(session, monitor, _NOW)
        await mark_failed(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    assert await _incidents(monitor_id) == [(_NOW, None)]
    assert await _events(monitor_id) == [("monitor.down", {"from_status": "new"}, False)]


async def test_fail_from_paused_opens_nothing() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-fail-paused@example.com")
        await mark_paused(session, monitor, _NOW)
        await mark_failed(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "paused"
    assert await _incidents(monitor_id) == []
    assert await _events(monitor_id) == [("monitor.paused", {"from_status": "new"}, True)]


@pytest.mark.parametrize("source", ["new", "up"])
async def test_missed_deadline_from_new_or_up_matches_fail(source: str) -> None:
    async with session_factory() as session:
        monitor = await _create(session, f"status-missed-{source}@example.com")
        if source == "up":
            await mark_succeeded(session, monitor, _NOW)
        await mark_missed(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "down"
    assert stored.next_expected_at is None
    assert await _incidents(monitor_id) == [(_LATER, None)]
    down = [event for event in await _events(monitor_id) if event[0] == "monitor.down"]
    assert down == [("monitor.down", {"from_status": source}, False)]


async def test_missed_deadline_from_down_or_paused_changes_nothing() -> None:
    async with session_factory() as session:
        down_monitor = await _create(session, "status-missed-down@example.com")
        await mark_failed(session, down_monitor, _NOW)
        await mark_missed(session, down_monitor, _LATER)
        down_id = down_monitor.id
        paused_monitor = await _create(session, "status-missed-paused@example.com")
        await mark_paused(session, paused_monitor, _NOW)
        await mark_missed(session, paused_monitor, _LATER)
        paused_id = await _finish(session, paused_monitor)

    assert await _incidents(down_id) == [(_NOW, None)]
    assert await _events(down_id) == [("monitor.down", {"from_status": "new"}, False)]
    stored = await _stored(paused_id)
    assert stored.status == "paused"
    assert await _incidents(paused_id) == []


@pytest.mark.parametrize("source", ["new", "up", "down"])
async def test_pause_from_running_states(source: str) -> None:
    async with session_factory() as session:
        monitor = await _create(session, f"status-pause-{source}@example.com")
        if source == "up":
            await mark_succeeded(session, monitor, _NOW)
        elif source == "down":
            await mark_failed(session, monitor, _NOW)
        await mark_paused(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "paused"
    assert stored.next_expected_at is None
    paused = [event for event in await _events(monitor_id) if event[0] == "monitor.paused"]
    assert paused == [("monitor.paused", {"from_status": source}, True)]


async def test_pause_when_paused_is_rejected() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-pause-again@example.com")
        await mark_paused(session, monitor, _NOW)
        with pytest.raises(MonitorConflict, match="already paused"):
            await mark_paused(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "paused"
    assert await _events(monitor_id) == [("monitor.paused", {"from_status": "new"}, True)]


async def test_resume_never_pinged_interval_returns_to_new() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-resume-new@example.com")
        await mark_paused(session, monitor, _NOW)
        await mark_resumed(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "new"
    assert stored.last_ping_at is None
    assert stored.next_expected_at is None
    assert await _events(monitor_id) == [
        ("monitor.paused", {"from_status": "new"}, True),
        ("monitor.resumed", {"to_status": "new"}, True),
    ]


async def test_resume_never_pinged_cron_sets_the_next_deadline() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-resume-cron@example.com", schedule=_CRON)
        await mark_paused(session, monitor, _NOW)
        await mark_resumed(session, monitor, _NOW)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "new"
    assert stored.next_expected_at == _CRON_DEADLINE


async def test_resume_after_a_ping_gets_a_fresh_window() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-resume-up@example.com")
        await mark_succeeded(session, monitor, _NOW)
        await mark_paused(session, monitor, _NOW)
        await mark_resumed(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "up"
    assert stored.last_ping_at == _NOW
    assert stored.next_expected_at == _LATER_DEADLINE
    assert ("monitor.resumed", {"to_status": "up"}, True) in await _events(monitor_id)
    assert await _incidents(monitor_id) == []


async def test_resume_with_an_open_incident_stays_down() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "status-resume-down@example.com")
        await mark_failed(session, monitor, _NOW)
        await mark_paused(session, monitor, _NOW)
        await mark_resumed(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == "down"
    assert stored.next_expected_at is None
    assert await _incidents(monitor_id) == [(_NOW, None)]
    assert ("monitor.resumed", {"to_status": "down"}, True) in await _events(monitor_id)


@pytest.mark.parametrize("source", ["new", "up", "down"])
async def test_resume_when_not_paused_is_rejected(source: str) -> None:
    async with session_factory() as session:
        monitor = await _create(session, f"status-resume-{source}@example.com")
        if source == "up":
            await mark_succeeded(session, monitor, _NOW)
        elif source == "down":
            await mark_failed(session, monitor, _NOW)
        with pytest.raises(MonitorConflict, match="not paused"):
            await mark_resumed(session, monitor, _LATER)
        monitor_id = await _finish(session, monitor)

    stored = await _stored(monitor_id)
    assert stored.status == source
