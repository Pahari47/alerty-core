"""Rebuild Redis queues from Postgres after a flush or a Redis restart."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import pytest
from redis.asyncio import Redis
from sqlalchemy import select

from alertify.auth.service import signup
from alertify.config import settings
from alertify.db.models.delivery import Channel, Event, Notification
from alertify.db.models.monitoring import Monitor
from alertify.db.session import session_factory
from alertify.delivery_queue import EVENTS_KEY, NOTIFICATIONS_KEY, RETRY_KEY
from alertify.due import DUE_KEY
from alertify.monitors import create_monitor
from alertify.monitors.status import mark_monitor_down
from alertify.notifications import enqueue_by_id
from alertify.notifications.message import AlertMessage
from alertify.rebuild import rebuild_queues
from alertify.redis import close_redis, get_redis
from services.forwarder.main import run_pass as forwarder_pass
from services.worker.main import run_pass as worker_pass
from tests.conftest import disable_default_email_channel

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_FROZEN_NOW = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
_PASS_NOW = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
_DEADLINE = datetime(2026, 3, 13, 14, 35, tzinfo=UTC)
_SLACK = {"webhook_url": "https://hooks.slack.com/services/T00/B00/secret"}
_LOCAL_REDIS_URL = "redis://127.0.0.1:6379/0"


async def _redis_reachable() -> bool:
    probe = Redis.from_url(
        _LOCAL_REDIS_URL,
        socket_connect_timeout=1,
        socket_timeout=1,
    )
    try:
        await probe.ping()
    except Exception:
        return False
    finally:
        await probe.aclose()
    return True


async def _flush_alerty(client: Redis) -> None:
    """Delete alerty:* only. Never FLUSHALL."""
    keys: list[bytes | str] = []
    async for key in client.scan_iter(match="alerty:*"):
        keys.append(key)
    if keys:
        await client.delete(*keys)


@pytest.fixture
async def redis_enabled_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Redis]:
    if not await _redis_reachable():
        pytest.skip("Redis is not reachable at redis://127.0.0.1:6379/0")
    monkeypatch.setattr(settings, "redis_url", _LOCAL_REDIS_URL)
    await close_redis()
    client = await get_redis()
    assert client is not None
    await _flush_alerty(client)
    try:
        yield client
    finally:
        await _flush_alerty(client)
        await close_redis()


async def _list_ids(client: Redis, key: str) -> list[str]:
    rows = await client.lrange(key, 0, -1)
    return [row.decode() if isinstance(row, bytes) else str(row) for row in rows]


async def _add_slack(session, workspace_id: uuid.UUID) -> None:
    await disable_default_email_channel(session, workspace_id)
    session.add(
        Channel(
            workspace_id=workspace_id,
            name="Slack",
            type="slack",
            config=_SLACK,
            enabled=True,
        )
    )


async def _overdue_monitor(email: str) -> uuid.UUID:
    async with session_factory() as session:
        created = await signup(session, "Ada", email, _PASSWORD)
        await _add_slack(session, created.workspace.id)
        monitor = await create_monitor(
            session,
            created.workspace.id,
            name="Nightly backup",
            grace_period_seconds=300,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=_FROZEN_NOW,
        )
        monitor.status = "up"
        monitor.next_expected_at = _DEADLINE
        monitor_id = monitor.id
        await session.commit()
    return monitor_id


async def _down_event(email: str) -> tuple[uuid.UUID, uuid.UUID]:
    async with session_factory() as session:
        created = await signup(session, "Ada", email, _PASSWORD)
        await _add_slack(session, created.workspace.id)
        monitor = await create_monitor(
            session,
            created.workspace.id,
            name="Nightly backup",
            grace_period_seconds=300,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=_FROZEN_NOW,
        )
        await mark_monitor_down(session, monitor, _FROZEN_NOW)
        monitor_id = monitor.id
        event_id = await session.scalar(
            select(Event.id).where(
                Event.monitor_id == monitor.id,
                Event.type == "monitor.down",
            )
        )
        await session.commit()
    assert isinstance(event_id, uuid.UUID)
    return monitor_id, event_id


async def _pending_notification(email: str) -> tuple[uuid.UUID, uuid.UUID]:
    monitor_id, event_id = await _down_event(email)
    async with session_factory() as session:
        event = await enqueue_by_id(session, event_id, _FROZEN_NOW)
        assert event is not None
        note_id = await session.scalar(
            select(Notification.id).where(Notification.event_id == event_id)
        )
        await session.commit()
    assert isinstance(note_id, uuid.UUID)
    return event_id, note_id


async def _status(monitor_id: uuid.UUID) -> str:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        return monitor.status


async def test_rebuild_restores_queues_and_redis_path_delivers(
    redis_enabled_settings: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    overdue_id = await _overdue_monitor("rebuild-overdue@example.com")
    _down_monitor_id, down_event_id = await _down_event("rebuild-down@example.com")
    pending_event_id, pending_note_id = await _pending_notification(
        "rebuild-pending@example.com"
    )
    await _flush_alerty(redis_enabled_settings)
    assert await redis_enabled_settings.zscore(DUE_KEY, str(overdue_id)) is None
    assert await _list_ids(redis_enabled_settings, EVENTS_KEY) == []
    assert await _list_ids(redis_enabled_settings, NOTIFICATIONS_KEY) == []

    await rebuild_queues(_PASS_NOW)

    assert await redis_enabled_settings.zscore(DUE_KEY, str(overdue_id)) is not None
    assert str(down_event_id) in await _list_ids(redis_enabled_settings, EVENTS_KEY)
    assert str(pending_note_id) in await _list_ids(
        redis_enabled_settings, NOTIFICATIONS_KEY
    )

    async def no_overdue_scan(session: object, now: object) -> None:
        raise AssertionError("postgres overdue scan")

    async def no_event_scan(session: object, now: object) -> None:
        raise AssertionError("postgres event scan")

    monkeypatch.setattr("services.worker.main.mark_one_overdue", no_overdue_scan)
    monkeypatch.setattr("services.forwarder.main.enqueue_one", no_event_scan)

    assert await worker_pass(_PASS_NOW) == 1
    assert await _status(overdue_id) == "down"

    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1

    delivered = await forwarder_pass(_PASS_NOW, sender=sender)
    assert delivered == 3
    assert calls == 3
    async with session_factory() as session:
        for event_id in (down_event_id, pending_event_id):
            event = await session.get(Event, event_id)
            assert event is not None
            assert event.processed_at is not None
        overdue_event = await session.scalar(
            select(Event).where(
                Event.monitor_id == overdue_id,
                Event.type == "monitor.down",
            )
        )
        assert overdue_event is not None
        assert overdue_event.processed_at is not None
        notes = (
            await session.scalars(
                select(Notification).where(
                    Notification.event_id.in_(
                        (down_event_id, pending_event_id, overdue_event.id)
                    )
                )
            )
        ).all()
        assert len(notes) == 3
        assert {note.status for note in notes} == {"sent"}


async def test_rebuild_twice_does_not_send_two_alerts(
    redis_enabled_settings: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _monitor_id, event_id = await _down_event("rebuild-twice@example.com")
    await _flush_alerty(redis_enabled_settings)
    await rebuild_queues(_PASS_NOW)
    await rebuild_queues(_PASS_NOW)
    assert await _list_ids(redis_enabled_settings, EVENTS_KEY) == [str(event_id)]

    async def no_event_scan(session: object, now: object) -> None:
        raise AssertionError("postgres event scan")

    monkeypatch.setattr("services.forwarder.main.enqueue_one", no_event_scan)
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1

    assert await forwarder_pass(_PASS_NOW, sender=sender) == 1
    assert calls == 1
    await rebuild_queues(_PASS_NOW)
    assert await forwarder_pass(_PASS_NOW, sender=sender) == 0
    assert calls == 1
    async with session_factory() as session:
        notes = (
            await session.scalars(
                select(Notification).where(Notification.event_id == event_id)
            )
        ).all()
        assert len(notes) == 1
        assert notes[0].status == "sent"


async def test_rebuild_puts_future_retries_on_the_retry_set(
    redis_enabled_settings: Redis,
) -> None:
    event_id, note_id = await _pending_notification("rebuild-retry@example.com")
    due_at = _PASS_NOW + timedelta(minutes=5)
    async with session_factory() as session:
        note = await session.get(Notification, note_id)
        assert note is not None
        note.next_attempt_at = due_at
        await session.commit()
    await _flush_alerty(redis_enabled_settings)
    await rebuild_queues(_PASS_NOW)
    assert str(note_id) not in await _list_ids(
        redis_enabled_settings, NOTIFICATIONS_KEY
    )
    score = await redis_enabled_settings.zscore(RETRY_KEY, str(note_id))
    assert score == pytest.approx(due_at.timestamp())
    async with session_factory() as session:
        event = await session.get(Event, event_id)
        assert event is not None
        assert event.processed_at is None


async def test_redis_down_rebuild_is_a_noop_and_postgres_still_delivers(
    redis_enabled_settings: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    overdue_id = await _overdue_monitor("rebuild-redis-down@example.com")
    _monitor_id, event_id = await _down_event("rebuild-forwarder-down@example.com")
    await _flush_alerty(redis_enabled_settings)

    async def down() -> bool:
        return False

    monkeypatch.setattr("alertify.rebuild.ping_redis", down)
    await rebuild_queues(_PASS_NOW)
    assert await redis_enabled_settings.zscore(DUE_KEY, str(overdue_id)) is None
    assert await _list_ids(redis_enabled_settings, EVENTS_KEY) == []

    monkeypatch.setattr("services.worker.main.ping_redis", down)
    monkeypatch.setattr("services.forwarder.main.ping_redis", down)
    assert await worker_pass(_PASS_NOW) == 1
    assert await _status(overdue_id) == "down"

    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1

    assert await forwarder_pass(_PASS_NOW, sender=sender) == 2
    assert calls == 2
    async with session_factory() as session:
        event = await session.get(Event, event_id)
        assert event is not None
        assert event.processed_at is not None
