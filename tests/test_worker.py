"""Rules the missed-ping worker shares with an explicit fail."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import signup
from alertify.db.models.delivery import Event, Notification
from alertify.db.models.monitoring import Incident, Monitor, Ping
from alertify.db.session import session_factory
from alertify.monitors import create_monitor, mark_monitor_down, pause_monitor

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_CRON = {"type": "cron", "expression": "0 9 * * 1-5", "timezone": "America/New_York"}
_FROZEN_NOW = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)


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
