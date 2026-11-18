"""Ping recording rules."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import cast

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import signup
from alertify.db.models.delivery import Event
from alertify.db.models.enums import PingKind
from alertify.db.models.monitoring import Incident, Monitor, Ping
from alertify.db.session import session_factory
from alertify.monitors import create_monitor, pause_monitor, resume_monitor, update_monitor
from alertify.monitors.status import mark_missed
from alertify.pings import InvalidExitCode, OnlyPost, PingNotFound, parse_exit_code, record_ping

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_CRON = {"type": "cron", "expression": "0 9 * * 1-5", "timezone": "America/New_York"}
_FROZEN_NOW = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
_WEEKDAY_DEADLINE = datetime(2026, 3, 16, 13, 5, tzinfo=UTC)


async def _create(
    session: AsyncSession,
    email: str,
    *,
    schedule: object | None = None,
    grace: int = 300,
    now: datetime = _FROZEN_NOW,
    name: str = "Nightly backup",
    description: str | None = None,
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
        description=description,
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


async def _runs(monitor_id: uuid.UUID) -> list[dict[str, object]]:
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
                "rid": row.rid,
                "duration_ms": row.duration_ms,
                "received_at": row.received_at,
            }
            for row in rows
        ]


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


def _of_type(events: list[dict[str, object]], event_type: str) -> list[dict[str, object]]:
    return [event for event in events if event["type"] == event_type]


async def test_unknown_token_inserts_nothing() -> None:
    token = "missing-ping-token-value"
    async with session_factory() as session:
        monitor = await _create(session, "missing@example.com")
        monitor_id = monitor.id
        await session.commit()
        with pytest.raises(PingNotFound) as caught:
            await record_ping(session, token, PingKind.SUCCESS, _FROZEN_NOW)
        assert str(caught.value) == "Ping token not found"
        assert token not in str(caught.value)
        count = await session.scalar(select(func.count()).select_from(Ping))
        assert count == 0

    assert await _pings(monitor_id) == []
    assert await _events(monitor_id) == []
    stored = await _stored(monitor_id)
    assert stored["status"] == "new"
    assert stored["last_ping_at"] is None


async def test_only_post_rejects_get_and_head_before_insert() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "only-post-rule@example.com")
        monitor.only_post = True
        token = monitor.ping_token
        monitor_id = monitor.id
        await session.commit()
        for method in ("GET", "HEAD", "head"):
            with pytest.raises(OnlyPost) as caught:
                await record_ping(
                    session,
                    token,
                    PingKind.SUCCESS,
                    _FROZEN_NOW,
                    method=method,
                    body="secret-body",
                )
            assert str(caught.value) == "Only POST"
            assert token not in str(caught.value)
            assert "secret-body" not in str(caught.value)
        count = await session.scalar(select(func.count()).select_from(Ping))
        assert count == 0
        await session.rollback()

    stored = await _stored(monitor_id)
    assert stored["status"] == "new"
    assert stored["last_ping_at"] is None
    assert await _pings(monitor_id) == []
    assert await _events(monitor_id) == []

    async with session_factory() as session:
        updated = await record_ping(
            session,
            token,
            PingKind.SUCCESS,
            _FROZEN_NOW,
            method="POST",
        )
        assert updated.status == "up"
        await session.commit()
    assert [row["kind"] for row in await _pings(monitor_id)] == ["success"]


async def test_naive_now_raises_and_inserts_nothing() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "naive@example.com")
        monitor_id = monitor.id
        token = monitor.ping_token
        await session.commit()
        with pytest.raises(ValueError):
            await record_ping(session, token, PingKind.SUCCESS, datetime(2026, 3, 13, 14, 0))
        count = await session.scalar(select(func.count()).select_from(Ping))
        assert count == 0

    stored = await _stored(monitor_id)
    assert stored["status"] == "new"
    assert stored["last_ping_at"] is None
    assert stored["next_expected_at"] is None
    assert await _pings(monitor_id) == []


async def test_record_ping_flushes_until_the_caller_commits() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "rollback@example.com")
        monitor_id = monitor.id
        token = monitor.ping_token
        await session.commit()
        await record_ping(session, token, PingKind.SUCCESS, _FROZEN_NOW)
        await session.rollback()

    stored = await _stored(monitor_id)
    assert stored["status"] == "new"
    assert stored["last_ping_at"] is None
    assert stored["next_expected_at"] is None
    assert await _pings(monitor_id) == []
    assert await _events(monitor_id) == []


async def test_success_on_new_interval() -> None:
    now = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "success-new@example.com", now=now)
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        updated = await record_ping(session, monitor.ping_token, PingKind.SUCCESS, now)
        assert updated.status == "up"
        assert updated.last_ping_at == now
        assert updated.next_expected_at == datetime(2026, 3, 13, 14, 35, tzinfo=UTC)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert stored["last_ping_at"] == now
    assert stored["next_expected_at"] == datetime(2026, 3, 13, 14, 35, tzinfo=UTC)
    assert await _pings(monitor_id) == [
        {"kind": "success", "received_at": now, "workspace_id": workspace_id},
    ]
    assert await _events(monitor_id) == [
        {
            "type": "ping.received",
            "payload": {},
            "processed_at": now,
            "workspace_id": workspace_id,
        }
    ]
    assert await _incidents(monitor_id) == []


async def test_second_success_while_up_moves_the_deadline_without_an_event() -> None:
    first = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    second = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "success-up@example.com", now=first)
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.SUCCESS, first)
        await session.commit()
        await record_ping(session, token, PingKind.SUCCESS, second)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert stored["last_ping_at"] == second
    assert stored["next_expected_at"] == datetime(2026, 3, 13, 15, 35, tzinfo=UTC)
    pings = await _pings(monitor_id)
    assert [ping["kind"] for ping in pings] == ["success", "success"]
    assert [ping["received_at"] for ping in pings] == [first, second]
    events = await _events(monitor_id)
    assert len(events) == 1
    assert events[0]["type"] == "ping.received"
    assert events[0]["processed_at"] == first
    assert await _incidents(monitor_id) == []


async def test_success_on_new_cron() -> None:
    created_at = datetime(2026, 3, 13, 12, 0, tzinfo=UTC)
    now = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(
            session,
            "success-cron@example.com",
            schedule=_CRON,
            now=created_at,
        )
        monitor_id = monitor.id
        assert monitor.next_expected_at != _WEEKDAY_DEADLINE
        await record_ping(session, monitor.ping_token, PingKind.SUCCESS, now)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert stored["last_ping_at"] == now
    assert stored["next_expected_at"] == datetime(2026, 3, 16, 13, 5, tzinfo=UTC)
    pings = await _pings(monitor_id)
    assert [ping["kind"] for ping in pings] == ["success"]
    events = await _events(monitor_id)
    assert len(events) == 1
    assert events[0]["type"] == "ping.received"
    assert events[0]["payload"] == {}
    assert events[0]["processed_at"] == now


async def test_start_on_new_sets_grace_deadline() -> None:
    now = _FROZEN_NOW
    async with session_factory() as session:
        monitor = await _create(session, "start-new@example.com", now=now)
        monitor_id = monitor.id
        await record_ping(session, monitor.ping_token, PingKind.START, now)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "new"
    assert stored["last_ping_at"] is None
    assert stored["next_expected_at"] == datetime(2026, 3, 13, 14, 5, tzinfo=UTC)
    assert [ping["kind"] for ping in await _pings(monitor_id)] == ["start"]
    assert await _events(monitor_id) == []
    assert await _incidents(monitor_id) == []


async def test_start_on_up_interval_sets_grace_deadline() -> None:
    ping_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    start_at = datetime(2026, 3, 13, 14, 10, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "start-up@example.com", now=ping_at)
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.SUCCESS, ping_at)
        await session.commit()
        await record_ping(session, token, PingKind.START, start_at)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert stored["last_ping_at"] == ping_at
    assert stored["next_expected_at"] == datetime(2026, 3, 13, 14, 15, tzinfo=UTC)
    assert [ping["kind"] for ping in await _pings(monitor_id)] == ["success", "start"]
    events = await _events(monitor_id)
    assert [event["type"] for event in events] == ["ping.received"]


async def test_start_on_up_cron_uses_grace_not_the_next_cron() -> None:
    ping_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    start_at = datetime(2026, 3, 13, 14, 10, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(
            session,
            "start-cron@example.com",
            schedule=_CRON,
            now=ping_at,
        )
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.SUCCESS, ping_at)
        await session.commit()
        await record_ping(session, token, PingKind.START, start_at)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert stored["last_ping_at"] == ping_at
    assert stored["next_expected_at"] == datetime(2026, 3, 13, 14, 15, tzinfo=UTC)
    assert stored["next_expected_at"] != datetime(2026, 3, 16, 13, 5, tzinfo=UTC)
    assert [ping["kind"] for ping in await _pings(monitor_id)] == ["success", "start"]
    assert [event["type"] for event in await _events(monitor_id)] == ["ping.received"]


async def test_start_on_down_leaves_the_incident_open() -> None:
    ping_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    failed_at = datetime(2026, 3, 13, 14, 20, tzinfo=UTC)
    start_at = datetime(2026, 3, 13, 14, 25, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "start-down@example.com", now=ping_at)
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.SUCCESS, ping_at)
        await record_ping(session, token, PingKind.FAIL, failed_at)
        await session.commit()
        await record_ping(session, token, PingKind.START, start_at)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["last_ping_at"] == ping_at
    assert stored["next_expected_at"] == datetime(2026, 3, 13, 14, 30, tzinfo=UTC)
    assert await _incidents(monitor_id) == [
        {
            "started_at": failed_at,
            "resolved_at": None,
            "workspace_id": workspace_id,
        }
    ]
    assert [ping["kind"] for ping in await _pings(monitor_id)] == ["success", "fail", "start"]
    events = await _events(monitor_id)
    assert sorted(str(event["type"]) for event in events) == ["monitor.down", "ping.received"]
    assert len(_of_type(events, "monitor.down")) == 1


async def test_fail_on_new_opens_one_incident() -> None:
    now = _FROZEN_NOW
    async with session_factory() as session:
        monitor = await _create(session, "fail-new@example.com", now=now)
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        await record_ping(session, monitor.ping_token, PingKind.FAIL, now)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["last_ping_at"] is None
    assert stored["next_expected_at"] is None
    assert await _incidents(monitor_id) == [
        {"started_at": now, "resolved_at": None, "workspace_id": workspace_id}
    ]
    assert await _pings(monitor_id) == [
        {"kind": "fail", "received_at": now, "workspace_id": workspace_id}
    ]
    events = await _events(monitor_id)
    assert len(events) == 1
    assert events[0]["type"] == "monitor.down"
    assert events[0]["payload"] == {"from_status": "new"}
    assert events[0]["processed_at"] is None
    assert events[0]["workspace_id"] == workspace_id


async def test_fail_on_up_opens_one_incident() -> None:
    ping_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    failed_at = datetime(2026, 3, 13, 14, 20, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "fail-up@example.com", now=ping_at)
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.SUCCESS, ping_at)
        await session.commit()
        await record_ping(session, token, PingKind.FAIL, failed_at)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["last_ping_at"] == ping_at
    assert stored["next_expected_at"] is None
    assert await _incidents(monitor_id) == [
        {
            "started_at": failed_at,
            "resolved_at": None,
            "workspace_id": workspace_id,
        }
    ]
    assert [ping["kind"] for ping in await _pings(monitor_id)] == ["success", "fail"]
    down = _of_type(await _events(monitor_id), "monitor.down")
    assert len(down) == 1
    assert down[0]["payload"] == {"from_status": "up"}
    assert down[0]["processed_at"] is None
    assert down[0]["workspace_id"] == workspace_id


async def test_fail_keeps_the_open_incident_when_the_index_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _FROZEN_NOW
    started = datetime(2026, 3, 13, 13, 0, tzinfo=UTC)
    hidden = {"calls": 0}
    original = AsyncSession.scalar

    async def scalar(self: AsyncSession, statement: object, *args: object, **kwargs: object):
        if "incidents" in str(statement).lower():
            hidden["calls"] += 1
            return None
        return await original(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "scalar", scalar)
    async with session_factory() as session:
        monitor = await _create(session, "conflict@example.com", now=now)
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        session.add(
            Incident(
                workspace_id=workspace_id,
                monitor_id=monitor.id,
                started_at=started,
            )
        )
        await session.commit()
        await record_ping(session, monitor.ping_token, PingKind.FAIL, now)
        await session.commit()

    assert hidden["calls"] == 1
    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["last_ping_at"] is None
    assert stored["next_expected_at"] is None
    assert await _incidents(monitor_id) == [
        {"started_at": started, "resolved_at": None, "workspace_id": workspace_id}
    ]
    events = await _events(monitor_id)
    assert len(events) == 1
    assert events[0]["type"] == "monitor.down"
    assert events[0]["payload"] == {"from_status": "new"}
    assert events[0]["processed_at"] is None


async def test_second_fail_keeps_one_open_incident() -> None:
    ping_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    first_fail = datetime(2026, 3, 13, 14, 20, tzinfo=UTC)
    second_fail = datetime(2026, 3, 13, 14, 40, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "fail-twice@example.com", now=ping_at)
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.SUCCESS, ping_at)
        await record_ping(session, token, PingKind.FAIL, first_fail)
        await session.commit()
        await record_ping(session, token, PingKind.FAIL, second_fail)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["last_ping_at"] == ping_at
    assert stored["next_expected_at"] is None
    assert await _incidents(monitor_id) == [
        {
            "started_at": first_fail,
            "resolved_at": None,
            "workspace_id": workspace_id,
        }
    ]
    assert [ping["kind"] for ping in await _pings(monitor_id)] == ["success", "fail", "fail"]
    assert [ping["received_at"] for ping in await _pings(monitor_id) if ping["kind"] == "fail"] == [
        first_fail,
        second_fail,
    ]
    down = _of_type(await _events(monitor_id), "monitor.down")
    assert len(down) == 1
    assert down[0]["payload"] == {"from_status": "up"}
    assert down[0]["processed_at"] is None


async def test_success_while_down_resolves_that_incident() -> None:
    ping_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    failed_at = datetime(2026, 3, 13, 14, 20, tzinfo=UTC)
    recovered_at = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "recover@example.com", now=ping_at)
        workspace_id = monitor.workspace_id
        other = await create_monitor(
            session,
            workspace_id,
            name="Other",
            grace_period_seconds=300,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=ping_at,
        )
        monitor_id = monitor.id
        other_id = other.id
        await record_ping(session, monitor.ping_token, PingKind.SUCCESS, ping_at)
        await record_ping(session, monitor.ping_token, PingKind.FAIL, failed_at)
        await record_ping(session, other.ping_token, PingKind.FAIL, failed_at)
        await session.commit()
        await record_ping(session, monitor.ping_token, PingKind.SUCCESS, recovered_at)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert stored["last_ping_at"] == recovered_at
    assert stored["next_expected_at"] == datetime(2026, 3, 13, 15, 35, tzinfo=UTC)
    assert await _incidents(monitor_id) == [
        {
            "started_at": failed_at,
            "resolved_at": recovered_at,
            "workspace_id": workspace_id,
        }
    ]
    other_stored = await _stored(other_id)
    assert other_stored["status"] == "down"
    assert await _incidents(other_id) == [
        {
            "started_at": failed_at,
            "resolved_at": None,
            "workspace_id": workspace_id,
        }
    ]
    recovered = _of_type(await _events(monitor_id), "monitor.recovered")
    assert len(recovered) == 1
    assert recovered[0]["payload"] == {"from_status": "down"}
    assert recovered[0]["processed_at"] is None
    assert recovered[0]["workspace_id"] == workspace_id


async def test_paused_success_sets_last_ping_and_writes_no_event() -> None:
    now = _FROZEN_NOW
    async with session_factory() as session:
        monitor = await _create(session, "paused-success@example.com", now=now)
        monitor_id = monitor.id
        await pause_monitor(session, monitor.workspace_id, monitor.id, now=now)
        await record_ping(session, monitor.ping_token, PingKind.SUCCESS, now)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "paused"
    assert stored["next_expected_at"] is None
    assert stored["last_ping_at"] == now
    assert [ping["kind"] for ping in await _pings(monitor_id)] == ["success"]
    assert [event["type"] for event in await _events(monitor_id)] == ["monitor.paused"]
    assert await _incidents(monitor_id) == []


async def test_paused_fail_opens_no_incident() -> None:
    now = _FROZEN_NOW
    async with session_factory() as session:
        monitor = await _create(session, "paused-fail@example.com", now=now)
        monitor_id = monitor.id
        await pause_monitor(session, monitor.workspace_id, monitor.id, now=now)
        await record_ping(session, monitor.ping_token, PingKind.FAIL, now)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "paused"
    assert stored["last_ping_at"] is None
    assert stored["next_expected_at"] is None
    assert await _incidents(monitor_id) == []
    assert [ping["kind"] for ping in await _pings(monitor_id)] == ["fail"]
    assert [event["type"] for event in await _events(monitor_id)] == ["monitor.paused"]


async def test_paused_start_leaves_deadline_and_last_ping() -> None:
    now = _FROZEN_NOW
    async with session_factory() as session:
        monitor = await _create(session, "paused-start@example.com", now=now)
        monitor_id = monitor.id
        await pause_monitor(session, monitor.workspace_id, monitor.id, now=now)
        await record_ping(session, monitor.ping_token, PingKind.START, now)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "paused"
    assert stored["next_expected_at"] is None
    assert stored["last_ping_at"] is None
    assert [ping["kind"] for ping in await _pings(monitor_id)] == ["start"]
    assert [event["type"] for event in await _events(monitor_id)] == ["monitor.paused"]


async def test_paused_pings_leave_an_open_incident() -> None:
    failed_at = datetime(2026, 3, 13, 14, 20, tzinfo=UTC)
    start_at = datetime(2026, 3, 13, 14, 25, tzinfo=UTC)
    again = datetime(2026, 3, 13, 14, 30, tzinfo=UTC)
    recovered_at = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "paused-incident@example.com", now=failed_at)
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.FAIL, failed_at)
        await pause_monitor(session, workspace_id, monitor_id, now=failed_at)
        await record_ping(session, token, PingKind.START, start_at)
        await record_ping(session, token, PingKind.FAIL, again)
        await record_ping(session, token, PingKind.SUCCESS, recovered_at)
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "paused"
    assert stored["next_expected_at"] is None
    assert stored["last_ping_at"] == recovered_at
    assert await _incidents(monitor_id) == [
        {
            "started_at": failed_at,
            "resolved_at": None,
            "workspace_id": workspace_id,
        }
    ]
    events = await _events(monitor_id)
    assert sorted(str(event["type"]) for event in events) == ["monitor.down", "monitor.paused"]
    assert len(_of_type(events, "monitor.down")) == 1


async def test_omitted_kind_uses_the_success_default() -> None:
    now = _FROZEN_NOW
    async with session_factory() as session:
        monitor = await _create(session, "default-kind@example.com", now=now)
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        session.add(
            Ping(
                workspace_id=workspace_id,
                monitor_id=monitor.id,
                received_at=now,
            )
        )
        await session.commit()

    assert await _pings(monitor_id) == [
        {"kind": "success", "received_at": now, "workspace_id": workspace_id}
    ]


async def test_kind_check_rejects_unknown_value() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "kind-check@example.com")
        session.add(
            Ping(
                workspace_id=monitor.workspace_id,
                monitor_id=monitor.id,
                kind="boom",
                received_at=_FROZEN_NOW,
            )
        )
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()


async def test_down_copies_the_latest_non_null_body() -> None:
    ping_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    started = datetime(2026, 3, 13, 14, 5, tzinfo=UTC)
    failed_at = datetime(2026, 3, 13, 14, 20, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "body-down@example.com", now=ping_at)
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.SUCCESS, ping_at, body="disk full")
        await record_ping(session, token, PingKind.START, started)
        await record_ping(session, token, PingKind.FAIL, failed_at)
        await session.commit()

    down = _of_type(await _events(monitor_id), "monitor.down")
    assert len(down) == 1
    assert down[0]["payload"] == {"from_status": "up", "body": "disk full"}


async def test_recovered_event_copies_the_success_body() -> None:
    failed_at = datetime(2026, 3, 13, 14, 20, tzinfo=UTC)
    recovered_at = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "body-recovered@example.com", now=failed_at)
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.FAIL, failed_at, body="disk full")
        await record_ping(session, token, PingKind.SUCCESS, recovered_at, body="cleared")
        await session.commit()

    recovered = _of_type(await _events(monitor_id), "monitor.recovered")
    assert len(recovered) == 1
    assert recovered[0]["payload"] == {"from_status": "down", "body": "cleared"}


async def test_missed_deadline_copies_the_latest_body_and_inserts_no_ping() -> None:
    ping_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    missed_at = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(session, "body-missed@example.com", now=ping_at)
        monitor_id = monitor.id
        await record_ping(
            session,
            monitor.ping_token,
            PingKind.SUCCESS,
            ping_at,
            body="disk full",
        )
        await session.commit()

    async with session_factory() as session:
        loaded = await session.get(Monitor, monitor_id)
        assert loaded is not None
        await mark_missed(session, loaded, missed_at)
        await session.commit()

    assert [ping["kind"] for ping in await _pings(monitor_id)] == ["success"]
    down = _of_type(await _events(monitor_id), "monitor.down")
    assert len(down) == 1
    assert down[0]["payload"] == {"from_status": "up", "body": "disk full"}


_RUNBOOK = "Nightly backup of the client database"


async def test_down_and_recovery_copy_description_and_pause_omits_it() -> None:
    ping_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    failed_at = datetime(2026, 3, 13, 14, 20, tzinfo=UTC)
    recovered_at = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
    paused_at = datetime(2026, 3, 13, 15, 5, tzinfo=UTC)
    resumed_at = datetime(2026, 3, 13, 15, 10, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(
            session,
            "description-copy@example.com",
            now=ping_at,
            description=f"  {_RUNBOOK}  ",
        )
        assert monitor.description == _RUNBOOK
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.SUCCESS, ping_at)
        await record_ping(session, token, PingKind.FAIL, failed_at, body="disk full")
        await record_ping(session, token, PingKind.SUCCESS, recovered_at, body="cleared")
        await pause_monitor(session, workspace_id, monitor_id, now=paused_at)
        await resume_monitor(session, workspace_id, monitor_id, now=resumed_at)
        await session.commit()

    events = await _events(monitor_id)
    received = _of_type(events, "ping.received")
    assert received[0]["payload"] == {}
    down = _of_type(events, "monitor.down")
    assert down[0]["payload"] == {
        "from_status": "up",
        "body": "disk full",
        "description": _RUNBOOK,
    }
    recovered = _of_type(events, "monitor.recovered")
    assert recovered[0]["payload"] == {
        "from_status": "down",
        "body": "cleared",
        "description": _RUNBOOK,
    }
    paused = _of_type(events, "monitor.paused")
    resumed = _of_type(events, "monitor.resumed")
    assert "description" not in paused[0]["payload"]
    assert "description" not in resumed[0]["payload"]
    assert "body" not in paused[0]["payload"]
    assert "body" not in resumed[0]["payload"]


async def test_clearing_description_omits_it_from_the_next_down_event() -> None:
    failed_at = datetime(2026, 3, 13, 14, 20, tzinfo=UTC)
    recovered_at = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
    again_at = datetime(2026, 3, 13, 16, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(
            session,
            "description-cleared@example.com",
            now=failed_at,
            description=_RUNBOOK,
        )
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.FAIL, failed_at, body="disk full")
        await record_ping(session, token, PingKind.SUCCESS, recovered_at)
        await update_monitor(
            session,
            workspace_id,
            monitor_id,
            now=recovered_at,
            description=None,
        )
        await session.commit()

    async with session_factory() as session:
        loaded = await session.get(Monitor, monitor_id)
        assert loaded is not None
        assert loaded.description is None
        token = loaded.ping_token
        await record_ping(session, token, PingKind.FAIL, again_at, body="disk full")
        await session.commit()

    downs = _of_type(await _events(monitor_id), "monitor.down")
    assert downs[0]["payload"]["description"] == _RUNBOOK
    assert downs[1]["payload"] == {"from_status": "up", "body": "disk full"}


async def test_missed_deadline_copies_description_without_a_body() -> None:
    ping_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    missed_at = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await _create(
            session,
            "description-missed@example.com",
            now=ping_at,
            description=_RUNBOOK,
        )
        monitor_id = monitor.id
        await record_ping(session, monitor.ping_token, PingKind.SUCCESS, ping_at)
        await session.commit()

    async with session_factory() as session:
        loaded = await session.get(Monitor, monitor_id)
        assert loaded is not None
        await mark_missed(session, loaded, missed_at)
        await session.commit()

    down = _of_type(await _events(monitor_id), "monitor.down")
    assert down[0]["payload"] == {"from_status": "up", "description": _RUNBOOK}


_RID_A = uuid.UUID("550e8400-e29b-41d4-a716-446655440000")
_RID_B = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")


async def test_same_rid_stores_the_gap_on_the_success_only() -> None:
    start = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    done = start + timedelta(seconds=2, microseconds=1500)
    async with session_factory() as session:
        monitor = await _create(session, "rid-gap@example.com", now=start)
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.START, start, rid=_RID_A)
        await session.refresh(monitor)
        assert monitor.status == "new"
        assert monitor.last_ping_at is None
        assert monitor.next_expected_at == start + timedelta(seconds=300)
        await record_ping(session, token, PingKind.SUCCESS, done, rid=_RID_A)
        await session.refresh(monitor)
        assert monitor.status == "up"
        await session.commit()

    assert await _runs(monitor_id) == [
        {"kind": "start", "rid": _RID_A, "duration_ms": None, "received_at": start},
        {"kind": "success", "rid": _RID_A, "duration_ms": 2001, "received_at": done},
    ]


async def test_overlapping_runs_keep_their_own_durations() -> None:
    start_a = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    start_b = start_a + timedelta(seconds=1)
    done_a = start_a + timedelta(seconds=4, microseconds=200)
    done_b = start_a + timedelta(seconds=9, microseconds=900)
    async with session_factory() as session:
        monitor = await _create(session, "rid-overlap@example.com", now=start_a)
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.START, start_a, rid=_RID_A)
        await record_ping(session, token, PingKind.START, start_b, rid=_RID_B)
        await record_ping(session, token, PingKind.SUCCESS, done_a, rid=_RID_A)
        await record_ping(session, token, PingKind.SUCCESS, done_b, rid=_RID_B)
        await session.commit()

    assert await _runs(monitor_id) == [
        {"kind": "start", "rid": _RID_A, "duration_ms": None, "received_at": start_a},
        {"kind": "start", "rid": _RID_B, "duration_ms": None, "received_at": start_b},
        {"kind": "success", "rid": _RID_A, "duration_ms": 4000, "received_at": done_a},
        {"kind": "success", "rid": _RID_B, "duration_ms": 8000, "received_at": done_b},
    ]


async def test_start_then_success_without_rid_moves_the_deadline() -> None:
    start = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    done = start + timedelta(seconds=12, microseconds=2500)
    async with session_factory() as session:
        monitor = await _create(session, "rid-none@example.com", now=start)
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.START, start)
        await session.refresh(monitor)
        assert monitor.status == "new"
        assert monitor.last_ping_at is None
        assert monitor.next_expected_at == start + timedelta(seconds=300)
        await record_ping(session, token, PingKind.SUCCESS, done)
        await session.refresh(monitor)
        assert monitor.status == "up"
        assert monitor.last_ping_at == done
        assert monitor.next_expected_at == done + timedelta(minutes=35)
        await session.commit()

    assert await _runs(monitor_id) == [
        {"kind": "start", "rid": None, "duration_ms": None, "received_at": start},
        {"kind": "success", "rid": None, "duration_ms": 12002, "received_at": done},
    ]


async def test_second_success_without_a_new_start_has_no_duration() -> None:
    start = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    first = start + timedelta(seconds=5)
    second = start + timedelta(seconds=9)
    async with session_factory() as session:
        monitor = await _create(session, "rid-second@example.com", now=start)
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.START, start)
        await record_ping(session, token, PingKind.SUCCESS, first)
        await record_ping(session, token, PingKind.SUCCESS, second)
        await session.commit()

    assert await _runs(monitor_id) == [
        {"kind": "start", "rid": None, "duration_ms": None, "received_at": start},
        {"kind": "success", "rid": None, "duration_ms": 5000, "received_at": first},
        {"kind": "success", "rid": None, "duration_ms": None, "received_at": second},
    ]


async def test_log_and_other_rid_leave_the_pair_in_place() -> None:
    start = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    logged = start + timedelta(seconds=1)
    other = start + timedelta(seconds=2)
    done = start + timedelta(seconds=6, microseconds=100)
    async with session_factory() as session:
        monitor = await _create(session, "rid-between@example.com", now=start)
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.START, start, rid=_RID_A)
        await record_ping(session, token, PingKind.LOG, logged, rid=_RID_A, body="note")
        await record_ping(session, token, PingKind.SUCCESS, other, rid=_RID_B)
        await record_ping(session, token, PingKind.SUCCESS, done, rid=_RID_A)
        await session.commit()

    assert await _runs(monitor_id) == [
        {"kind": "start", "rid": _RID_A, "duration_ms": None, "received_at": start},
        {"kind": "log", "rid": _RID_A, "duration_ms": None, "received_at": logged},
        {"kind": "success", "rid": _RID_B, "duration_ms": None, "received_at": other},
        {"kind": "success", "rid": _RID_A, "duration_ms": 6000, "received_at": done},
    ]


async def test_fail_with_rid_stores_duration_and_marks_down() -> None:
    start = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    failed = start + timedelta(seconds=8, microseconds=1500)
    async with session_factory() as session:
        monitor = await _create(session, "rid-fail@example.com", now=start)
        monitor_id = monitor.id
        workspace_id = monitor.workspace_id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.START, start, rid=_RID_A)
        await record_ping(
            session,
            token,
            PingKind.FAIL,
            failed,
            rid=_RID_A,
            body="disk full",
        )
        await session.commit()

    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["last_ping_at"] is None
    assert stored["next_expected_at"] is None
    assert await _runs(monitor_id) == [
        {"kind": "start", "rid": _RID_A, "duration_ms": None, "received_at": start},
        {"kind": "fail", "rid": _RID_A, "duration_ms": 8001, "received_at": failed},
    ]
    assert await _incidents(monitor_id) == [
        {"started_at": failed, "resolved_at": None, "workspace_id": workspace_id}
    ]
    down = _of_type(await _events(monitor_id), "monitor.down")
    assert len(down) == 1
    assert down[0]["payload"] == {"from_status": "new", "body": "disk full"}
    assert "duration_ms" not in down[0]["payload"]
    assert "rid" not in down[0]["payload"]


async def test_gap_longer_than_72_hours_is_stored() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    done = start + timedelta(hours=72, seconds=1, microseconds=999)
    async with session_factory() as session:
        monitor = await _create(session, "rid-long@example.com", now=start)
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.START, start, rid=_RID_A)
        await record_ping(session, token, PingKind.SUCCESS, done, rid=_RID_A)
        await session.commit()

    assert await _runs(monitor_id) == [
        {"kind": "start", "rid": _RID_A, "duration_ms": None, "received_at": start},
        {"kind": "success", "rid": _RID_A, "duration_ms": 259_201_000, "received_at": done},
    ]


async def test_sub_millisecond_gap_is_zero() -> None:
    start = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    done = start + timedelta(microseconds=999)
    async with session_factory() as session:
        monitor = await _create(session, "rid-zero@example.com", now=start)
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.START, start, rid=_RID_A)
        await record_ping(session, token, PingKind.SUCCESS, done, rid=_RID_A)
        await session.commit()

    assert (await _runs(monitor_id))[1]["duration_ms"] == 0


def test_parse_exit_code_accepts_leading_zeros() -> None:
    assert parse_exit_code("0") == 0
    assert parse_exit_code("00") == 0
    assert parse_exit_code("007") == 7
    assert parse_exit_code("255") == 255


@pytest.mark.parametrize(
    "segment",
    ["", "-1", "+1", "1.5", "256", "9" * 40, "start", "nope", " 1", "00.0"],
)
def test_parse_exit_code_rejects_anything_outside_0_through_255(segment: str) -> None:
    with pytest.raises(InvalidExitCode):
        parse_exit_code(segment)


async def test_record_ping_rejects_an_exit_code_before_reading_a_monitor() -> None:
    async with session_factory() as session:
        with pytest.raises(ValueError):
            await record_ping(
                session,
                "not-a-token",
                PingKind.FAIL,
                _FROZEN_NOW,
                exit_code=256,
            )
        with pytest.raises(ValueError):
            await record_ping(
                session,
                "not-a-token",
                PingKind.SUCCESS,
                _FROZEN_NOW,
                exit_code=cast(int, True),
            )
        with pytest.raises(ValueError):
            await record_ping(
                session,
                "not-a-token",
                PingKind.LOG,
                _FROZEN_NOW,
                exit_code=0,
            )
        await session.rollback()


async def test_exit_code_check_allows_null_and_rejects_out_of_range() -> None:
    async with session_factory() as session:
        monitor = await _create(session, "exit-ok@example.com")
        monitor_id = monitor.id
        token = monitor.ping_token
        await record_ping(session, token, PingKind.SUCCESS, _FROZEN_NOW)
        await record_ping(
            session,
            token,
            PingKind.SUCCESS,
            _FROZEN_NOW + timedelta(seconds=1),
            exit_code=0,
        )
        await record_ping(
            session,
            token,
            PingKind.FAIL,
            _FROZEN_NOW + timedelta(seconds=2),
            exit_code=255,
        )
        await record_ping(
            session,
            token,
            PingKind.START,
            _FROZEN_NOW + timedelta(seconds=3),
        )
        await record_ping(
            session,
            token,
            PingKind.LOG,
            _FROZEN_NOW + timedelta(seconds=4),
        )
        await session.commit()

    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Ping)
                .where(Ping.monitor_id == monitor_id)
                .order_by(Ping.received_at, Ping.id)
            )
        ).all()
        assert [(row.kind, row.exit_code) for row in rows] == [
            ("success", None),
            ("success", 0),
            ("fail", 255),
            ("start", None),
            ("log", None),
        ]

    async with session_factory() as session:
        monitor = await _create(session, "exit-high@example.com")
        session.add(
            Ping(
                workspace_id=monitor.workspace_id,
                monitor_id=monitor.id,
                kind="fail",
                received_at=_FROZEN_NOW,
                exit_code=256,
            )
        )
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

    async with session_factory() as session:
        monitor = await _create(session, "exit-sign@example.com")
        session.add(
            Ping(
                workspace_id=monitor.workspace_id,
                monitor_id=monitor.id,
                kind="fail",
                received_at=_FROZEN_NOW,
                exit_code=-1,
            )
        )
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()


async def test_exit_code_fail_is_not_copied_into_the_event() -> None:
    failed_at = _FROZEN_NOW
    async with session_factory() as session:
        monitor = await _create(session, "exit-event@example.com", now=failed_at)
        monitor_id = monitor.id
        await record_ping(
            session,
            monitor.ping_token,
            PingKind.FAIL,
            failed_at,
            exit_code=1,
            body="disk full",
        )
        await session.commit()

    down = _of_type(await _events(monitor_id), "monitor.down")
    assert len(down) == 1
    assert down[0]["payload"] == {"from_status": "new", "body": "disk full"}
    assert "exit_code" not in down[0]["payload"]
