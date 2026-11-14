"""Rules the missed-ping worker shares with an explicit fail."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import signup
from alertify.checks import mark_one_overdue
from alertify.db.models.delivery import Event, Notification
from alertify.db.models.monitoring import Incident, Monitor, Ping
from alertify.db.session import session_factory
from alertify.monitors import create_monitor, mark_monitor_down, pause_monitor
from services.worker.main import run_pass

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_CRON = {"type": "cron", "expression": "0 9 * * 1-5", "timezone": "America/New_York"}
_FROZEN_NOW = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
_PASS_NOW = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)


async def _create(
    session: AsyncSession,
    email: str,
    *,
    schedule: object | None = None,
    grace: int = 300,
    now: datetime = _FROZEN_NOW,
    name: str = "Nightly backup",
) -> Monitor:
    created = await signup(session, "Ada", email, _PASSWORD)
    return await create_monitor(
        session,
        created.workspace.id,
        name=name,
        grace_period_seconds=grace,
        project_id=None,
        tags=[],
        schedule=_INTERVAL if schedule is None else schedule,
        now=now,
    )


async def _stored(monitor_id: uuid.UUID) -> dict[str, object]:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        return {
            "status": monitor.status,
            "last_ping_at": monitor.last_ping_at,
            "next_expected_at": monitor.next_expected_at,
            "workspace_id": monitor.workspace_id,
        }


async def _pings(monitor_id: uuid.UUID) -> list[dict[str, object]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Ping)
                .where(Ping.monitor_id == monitor_id)
                .order_by(Ping.received_at, Ping.id)
            )
        ).all()
        return [
            {
                "kind": row.kind,
                "received_at": row.received_at,
                "workspace_id": row.workspace_id,
            }
            for row in rows
        ]


async def _events(monitor_id: uuid.UUID) -> list[dict[str, object]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Event)
                .where(Event.monitor_id == monitor_id)
                .order_by(Event.created_at, Event.id)
            )
        ).all()
        return [
            {
                "type": row.type,
                "payload": dict(row.payload),
                "processed_at": row.processed_at,
                "workspace_id": row.workspace_id,
            }
            for row in rows
        ]


async def _incidents(monitor_id: uuid.UUID) -> list[dict[str, object]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Incident)
                .where(Incident.monitor_id == monitor_id)
                .order_by(Incident.started_at, Incident.id)
            )
        ).all()
        return [
            {
                "started_at": row.started_at,
                "resolved_at": row.resolved_at,
                "workspace_id": row.workspace_id,
            }
            for row in rows
        ]


async def _notification_count() -> int:
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(Notification))
        return int(count or 0)


async def test_mark_monitor_down_on_up_opens_one_incident() -> None:
    now = _FROZEN_NOW
    later = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
    deadline = datetime(2026, 3, 13, 14, 35, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "worker-up@example.com", now=now)
        monitor.status = "up"
        monitor.next_expected_at = deadline
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        await session.commit()
        await mark_monitor_down(session, monitor, now)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["last_ping_at"] is None
    assert stored["next_expected_at"] is None
    assert await _incidents(monitor_id) == [
        {"started_at": now, "resolved_at": None, "workspace_id": workspace_id}
    ]
    assert await _events(monitor_id) == [
        {
            "type": "monitor.down",
            "payload": {"from_status": "up"},
            "processed_at": None,
            "workspace_id": workspace_id,
        }
    ]
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0

    async with session_factory() as session:
        again = await session.get(Monitor, monitor_id)
        assert again is not None
        await mark_monitor_down(session, again, later)
        await session.commit()

    assert await _stored(monitor_id) == stored
    assert await _incidents(monitor_id) == [
        {"started_at": now, "resolved_at": None, "workspace_id": workspace_id}
    ]
    assert await _events(monitor_id) == [
        {
            "type": "monitor.down",
            "payload": {"from_status": "up"},
            "processed_at": None,
            "workspace_id": workspace_id,
        }
    ]
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0


async def test_mark_monitor_down_on_new_opens_one_incident() -> None:
    created_at = datetime(2026, 3, 13, 12, 0, tzinfo=UTC)
    now = _FROZEN_NOW
    async with session_factory() as session:
        monitor = await _create(
            session,
            "worker-new@example.com",
            schedule=_CRON,
            now=created_at,
        )
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        assert monitor.status == "new"
        assert monitor.next_expected_at is not None
        await session.commit()
        await mark_monitor_down(session, monitor, now)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["last_ping_at"] is None
    assert stored["next_expected_at"] is None
    assert await _incidents(monitor_id) == [
        {"started_at": now, "resolved_at": None, "workspace_id": workspace_id}
    ]
    assert await _events(monitor_id) == [
        {
            "type": "monitor.down",
            "payload": {"from_status": "new"},
            "processed_at": None,
            "workspace_id": workspace_id,
        }
    ]
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0


async def test_mark_monitor_down_on_paused_changes_nothing() -> None:
    now = _FROZEN_NOW
    deadline = datetime(2026, 3, 13, 16, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "worker-paused@example.com", now=now)
        await pause_monitor(session, monitor.workspace_id, monitor.id, now=now)
        monitor.next_expected_at = deadline
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        await session.commit()

    before = await _stored(monitor_id)
    events_before = await _events(monitor_id)
    async with session_factory() as session:
        paused = await session.get(Monitor, monitor_id)
        assert paused is not None
        await mark_monitor_down(session, paused, now)
        await session.commit()

    assert await _stored(monitor_id) == before
    assert before["status"] == "paused"
    assert before["last_ping_at"] is None
    assert before["next_expected_at"] == deadline
    assert await _incidents(monitor_id) == []
    assert await _events(monitor_id) == events_before
    assert events_before == [
        {
            "type": "monitor.paused",
            "payload": {"from_status": "new"},
            "processed_at": now,
            "workspace_id": workspace_id,
        }
    ]
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0


async def test_mark_monitor_down_rejects_naive_now() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "worker-naive@example.com")
        monitor_id = monitor.id
        with pytest.raises(ValueError):
            await mark_monitor_down(session, monitor, datetime(2026, 3, 13, 14, 0))
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "new"
    assert stored["last_ping_at"] is None
    assert stored["next_expected_at"] is None
    assert await _incidents(monitor_id) == []
    assert await _events(monitor_id) == []
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0


def _down_event(workspace_id: uuid.UUID, from_status: str) -> dict[str, object]:
    return {
        "type": "monitor.down",
        "payload": {"from_status": from_status},
        "processed_at": None,
        "workspace_id": workspace_id,
    }


def _open_incident(workspace_id: uuid.UUID, started_at: datetime) -> dict[str, object]:
    return {"started_at": started_at, "resolved_at": None, "workspace_id": workspace_id}


async def test_run_pass_marks_overdue_up_monitor_once() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "scan-up@example.com", now=_FROZEN_NOW)
        monitor.status = "up"
        monitor.next_expected_at = datetime(2026, 3, 13, 14, 59, tzinfo=UTC)
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        await session.commit()

    assert await run_pass(_PASS_NOW) == 1
    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["last_ping_at"] is None
    assert stored["next_expected_at"] is None
    incidents = [_open_incident(workspace_id, _PASS_NOW)]
    events = [_down_event(workspace_id, "up")]
    assert await _incidents(monitor_id) == incidents
    assert await _events(monitor_id) == events
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0

    assert await run_pass(_PASS_NOW) == 0
    assert await _stored(monitor_id) == stored
    assert await _incidents(monitor_id) == incidents
    assert await _events(monitor_id) == events
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0


async def test_run_pass_marks_monitor_due_at_exactly_now() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "scan-exact@example.com", now=_FROZEN_NOW)
        monitor.status = "up"
        monitor.next_expected_at = _PASS_NOW
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        await session.commit()

    assert await run_pass(_PASS_NOW) == 1
    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["next_expected_at"] is None
    assert await _incidents(monitor_id) == [_open_incident(workspace_id, _PASS_NOW)]
    assert await _events(monitor_id) == [_down_event(workspace_id, "up")]
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0


async def test_run_pass_leaves_monitor_due_after_now() -> None:
    deadline = datetime(2026, 3, 13, 15, 1, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "scan-future@example.com", now=_FROZEN_NOW)
        monitor.status = "up"
        monitor.next_expected_at = deadline
        monitor_id = monitor.id
        await session.commit()

    before = await _stored(monitor_id)
    assert await run_pass(_PASS_NOW) == 0
    assert await _stored(monitor_id) == before
    assert before["status"] == "up"
    assert before["next_expected_at"] == deadline
    assert await _incidents(monitor_id) == []
    assert await _events(monitor_id) == []
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0


async def test_run_pass_leaves_new_monitor_without_deadline() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "scan-new-open@example.com", now=_FROZEN_NOW)
        assert monitor.status == "new"
        assert monitor.next_expected_at is None
        monitor_id = monitor.id
        await session.commit()

    assert await run_pass(_PASS_NOW) == 0
    stored = await _stored(monitor_id)
    assert stored["status"] == "new"
    assert stored["next_expected_at"] is None
    assert await _incidents(monitor_id) == []
    assert await _events(monitor_id) == []
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0


async def test_run_pass_marks_new_monitor_that_never_pinged() -> None:
    async with session_factory() as session:
        monitor = await _create(
            session,
            "scan-cron@example.com",
            schedule=_CRON,
            now=datetime(2026, 3, 13, 12, 0, tzinfo=UTC),
        )
        assert monitor.status == "new"
        assert monitor.last_ping_at is None
        monitor.next_expected_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        await session.commit()

    assert await run_pass(_PASS_NOW) == 1
    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["last_ping_at"] is None
    assert stored["next_expected_at"] is None
    assert await _incidents(monitor_id) == [_open_incident(workspace_id, _PASS_NOW)]
    assert await _events(monitor_id) == [_down_event(workspace_id, "new")]
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0


async def test_run_pass_leaves_paused_monitor_with_a_past_deadline() -> None:
    deadline = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "scan-paused@example.com", now=_FROZEN_NOW)
        await pause_monitor(session, monitor.workspace_id, monitor.id, now=_FROZEN_NOW)
        monitor.next_expected_at = deadline
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        await session.commit()

    before = await _stored(monitor_id)
    events_before = await _events(monitor_id)
    assert await run_pass(_PASS_NOW) == 0
    assert await _stored(monitor_id) == before
    assert before["status"] == "paused"
    assert before["next_expected_at"] == deadline
    assert await _incidents(monitor_id) == []
    assert await _events(monitor_id) == events_before
    assert events_before == [
        {
            "type": "monitor.paused",
            "payload": {"from_status": "new"},
            "processed_at": _FROZEN_NOW,
            "workspace_id": workspace_id,
        }
    ]
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0


async def test_run_pass_leaves_down_monitor_with_one_incident() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "scan-down@example.com", now=_FROZEN_NOW)
        monitor.status = "up"
        monitor.next_expected_at = datetime(2026, 3, 13, 14, 30, tzinfo=UTC)
        await mark_monitor_down(session, monitor, _FROZEN_NOW)
        monitor.next_expected_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        await session.commit()

    incidents = [_open_incident(workspace_id, _FROZEN_NOW)]
    events = [_down_event(workspace_id, "up")]
    assert await _incidents(monitor_id) == incidents
    assert await _events(monitor_id) == events

    assert await run_pass(_PASS_NOW) == 0
    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["next_expected_at"] == datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    assert await _incidents(monitor_id) == incidents
    assert await _events(monitor_id) == events
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0


async def test_run_pass_marks_two_overdue_monitors() -> None:
    async with session_factory() as session:
        first = await _create(session, "scan-two-a@example.com", now=_FROZEN_NOW, name="First")
        first.status = "up"
        first.next_expected_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
        first_id = first.id
        first_workspace = first.workspace_id
        second = await _create(session, "scan-two-b@example.com", now=_FROZEN_NOW, name="Second")
        second.status = "up"
        second.next_expected_at = datetime(2026, 3, 13, 14, 30, tzinfo=UTC)
        second_id = second.id
        second_workspace = second.workspace_id
        await session.commit()

    assert await run_pass(_PASS_NOW) == 2
    assert await _incidents(first_id) == [_open_incident(first_workspace, _PASS_NOW)]
    assert await _incidents(second_id) == [_open_incident(second_workspace, _PASS_NOW)]
    assert await _events(first_id) == [_down_event(first_workspace, "up")]
    assert await _events(second_id) == [_down_event(second_workspace, "up")]
    assert await _pings(first_id) == []
    assert await _pings(second_id) == []
    assert await _notification_count() == 0


async def test_concurrent_mark_one_overdue_claims_one_monitor() -> None:
    deadline = datetime(2026, 3, 13, 14, 59, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "scan-race@example.com", now=_FROZEN_NOW)
        monitor.status = "up"
        monitor.next_expected_at = deadline
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        await session.commit()

    barrier = asyncio.Barrier(2)
    results: list[uuid.UUID | None] = []

    async def claim() -> None:
        async with session_factory() as session:
            found = await mark_one_overdue(session, _PASS_NOW)
            found_id = None if found is None else found.id
            await barrier.wait()
            if found_id is None:
                await session.rollback()
            else:
                await session.commit()
            results.append(found_id)

    await asyncio.wait_for(asyncio.gather(claim(), claim()), timeout=10)

    assert results.count(monitor_id) == 1
    assert results.count(None) == 1
    assert await _incidents(monitor_id) == [_open_incident(workspace_id, _PASS_NOW)]
    assert await _events(monitor_id) == [_down_event(workspace_id, "up")]
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0


async def test_mark_one_overdue_rejects_naive_now() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "scan-naive@example.com", now=_FROZEN_NOW)
        monitor.status = "up"
        monitor.next_expected_at = datetime(2026, 3, 13, 14, 59, tzinfo=UTC)
        monitor_id = monitor.id
        await session.commit()
        with pytest.raises(ValueError):
            await mark_one_overdue(session, datetime(2026, 3, 13, 15, 0))
        await session.rollback()

    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert stored["next_expected_at"] == datetime(2026, 3, 13, 14, 59, tzinfo=UTC)
    assert await _incidents(monitor_id) == []
    assert await _events(monitor_id) == []
    assert await _pings(monitor_id) == []
    assert await _notification_count() == 0
