"""Redis delivery queue. Empty REDIS_URL keeps the Postgres forwarder scan."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import select

from alertify.config import settings
from alertify.db.models.delivery import Channel, Event, Notification
from alertify.db.session import session_factory
from alertify.delivery_queue import (
    EVENTS_KEY,
    NOTIFICATIONS_KEY,
    RETRY_KEY,
    enqueue_notification,
    wait_event_id,
)
from alertify.locks import acquire_lock, notification_lock_key, release_lock
from alertify.notifications import DeliveryError, enqueue_by_id
from alertify.notifications.message import AlertMessage
from alertify.redis import close_redis, get_redis
from services.forwarder.main import run_pass
from services.ingest.main import app as ingest_app
from tests.conftest import confirm_signup, disable_default_email_channel

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_NOW = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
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


@pytest.fixture
async def ingest() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=ingest_app)
    async with AsyncClient(transport=transport, base_url="http://ingest") as client:
        yield client


async def _signup(client: AsyncClient, email: str) -> None:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    await confirm_signup(client, email)


async def _monitor_with_slack(client: AsyncClient, email: str) -> tuple[uuid.UUID, str]:
    await _signup(client, email)
    created = await client.post(
        "/v1/monitors",
        json={
            "name": "Nightly backup",
            "grace_period_seconds": 300,
            "schedule": _INTERVAL,
            "only_post": False,
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    monitor_id = uuid.UUID(str(body["id"]))
    token = str(body["ping_token"])
    async with session_factory() as session:
        from alertify.db.models.monitoring import Monitor

        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        await disable_default_email_channel(session, monitor.workspace_id)
        session.add(
            Channel(
                workspace_id=monitor.workspace_id,
                name="Slack",
                type="slack",
                config=_SLACK,
                enabled=True,
            )
        )
        await session.commit()
    return monitor_id, token


async def _down_event_id(monitor_id: uuid.UUID) -> uuid.UUID:
    async with session_factory() as session:
        event_id = await session.scalar(
            select(Event.id).where(
                Event.monitor_id == monitor_id,
                Event.type == "monitor.down",
            )
        )
    assert isinstance(event_id, uuid.UUID)
    return event_id


async def _list_ids(client: Redis, key: str) -> list[str]:
    rows = await client.lrange(key, 0, -1)
    return [row.decode() if isinstance(row, bytes) else str(row) for row in rows]


async def test_fail_ping_enqueues_an_event_id(
    client: AsyncClient,
    ingest: AsyncClient,
    redis_enabled_settings: Redis,
) -> None:
    monitor_id, token = await _monitor_with_slack(client, "deliver-enqueue@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    failed = await ingest.post(f"/ping/{token}/fail")
    assert failed.status_code == 200
    event_id = await _down_event_id(monitor_id)
    assert str(event_id) in await _list_ids(redis_enabled_settings, EVENTS_KEY)


async def test_redis_forwarder_sends_without_the_postgres_event_scan(
    client: AsyncClient,
    ingest: AsyncClient,
    redis_enabled_settings: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor_id, token = await _monitor_with_slack(client, "deliver-redis@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    assert (await ingest.post(f"/ping/{token}/fail")).status_code == 200
    event_id = await _down_event_id(monitor_id)

    async def no_scan(session: object, now: object) -> None:
        raise AssertionError("postgres event scan")

    monkeypatch.setattr("services.forwarder.main.enqueue_one", no_scan)
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1

    assert await run_pass(_NOW, sender=sender) == 1
    assert calls == 1
    async with session_factory() as session:
        event = await session.get(Event, event_id)
        assert event is not None
        assert event.processed_at is not None
        note = await session.scalar(select(Notification).where(Notification.event_id == event_id))
        assert note is not None
        assert note.status == "sent"


async def test_brpop_wait_then_pass_still_delivers_that_event(
    client: AsyncClient,
    ingest: AsyncClient,
    redis_enabled_settings: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor_id, token = await _monitor_with_slack(client, "deliver-brpop@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    assert (await ingest.post(f"/ping/{token}/fail")).status_code == 200
    event_id = await _down_event_id(monitor_id)
    assert str(event_id) in await _list_ids(redis_enabled_settings, EVENTS_KEY)

    waited = await wait_event_id(1)
    assert waited == event_id
    assert str(event_id) not in await _list_ids(redis_enabled_settings, EVENTS_KEY)

    async def no_scan(session: object, now: object) -> None:
        raise AssertionError("postgres event scan")

    monkeypatch.setattr("services.forwarder.main.enqueue_one", no_scan)
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1

    assert await run_pass(_NOW, sender=sender, first_event_id=waited) == 1
    assert calls == 1
    async with session_factory() as session:
        event = await session.get(Event, event_id)
        assert event is not None
        assert event.processed_at is not None
        note = await session.scalar(select(Notification).where(Notification.event_id == event_id))
        assert note is not None
        assert note.status == "sent"


async def test_retryable_failure_lands_on_retry_and_can_be_claimed_when_due(
    client: AsyncClient,
    ingest: AsyncClient,
    redis_enabled_settings: Redis,
) -> None:
    monitor_id, token = await _monitor_with_slack(client, "deliver-retry@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    assert (await ingest.post(f"/ping/{token}/fail")).status_code == 200
    event_id = await _down_event_id(monitor_id)
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise DeliveryError("Connection failed", retryable=True)

    assert await run_pass(_NOW, sender=sender) == 1
    assert calls == 1
    async with session_factory() as session:
        note = await session.scalar(select(Notification).where(Notification.event_id == event_id))
        assert note is not None
        assert note.status == "pending"
        note_id = note.id
        due_at = note.next_attempt_at
    assert due_at == _NOW + timedelta(minutes=1)
    score = await redis_enabled_settings.zscore(RETRY_KEY, str(note_id))
    assert score == pytest.approx(due_at.timestamp())

    due = _NOW + timedelta(minutes=1)
    assert await run_pass(due, sender=sender) == 1
    assert calls == 2
    async with session_factory() as session:
        note = await session.scalar(select(Notification).where(Notification.event_id == event_id))
        assert note is not None
        assert note.status == "sent"
        event = await session.get(Event, event_id)
        assert event is not None
        assert event.processed_at == due


async def test_second_notification_lock_skips_the_send(
    client: AsyncClient,
    ingest: AsyncClient,
    redis_enabled_settings: Redis,
) -> None:
    monitor_id, token = await _monitor_with_slack(client, "deliver-lock@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    assert (await ingest.post(f"/ping/{token}/fail")).status_code == 200
    event_id = await _down_event_id(monitor_id)
    async with session_factory() as session:
        event = await enqueue_by_id(session, event_id, _NOW)
        assert event is not None
        await session.commit()
        note = await session.scalar(select(Notification).where(Notification.event_id == event_id))
        assert note is not None
        note_id = note.id
    await redis_enabled_settings.delete(EVENTS_KEY)
    await enqueue_notification(note_id)
    key = notification_lock_key(note_id)
    lock_token = await acquire_lock(key, 30)
    assert lock_token is not None
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1

    try:
        assert await run_pass(_NOW, sender=sender) == 0
        assert calls == 0
        async with session_factory() as session:
            note = await session.get(Notification, note_id)
            assert note is not None
            assert note.status == "pending"
    finally:
        await release_lock(key, lock_token)

    assert str(note_id) in await _list_ids(redis_enabled_settings, NOTIFICATIONS_KEY)
    assert await run_pass(_NOW, sender=sender) == 1
    assert calls == 1


async def test_redis_down_forwarder_still_delivers_via_postgres(
    redis_enabled_settings: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from alertify.auth.service import signup
    from alertify.monitors import create_monitor
    from alertify.monitors.status import mark_monitor_down

    async with session_factory() as session:
        created = await signup(session, "Ada", "deliver-down@example.com", _PASSWORD)
        await disable_default_email_channel(session, created.workspace.id)
        monitor = await create_monitor(
            session,
            created.workspace.id,
            name="Nightly backup",
            grace_period_seconds=300,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=_NOW,
        )
        await mark_monitor_down(session, monitor, _NOW)
        session.add(
            Channel(
                workspace_id=created.workspace.id,
                name="Slack",
                type="slack",
                config=_SLACK,
                enabled=True,
            )
        )
        event_id = await session.scalar(
            select(Event.id).where(
                Event.monitor_id == monitor.id,
                Event.type == "monitor.down",
            )
        )
        await session.commit()
    assert isinstance(event_id, uuid.UUID)

    async def down() -> bool:
        return False

    monkeypatch.setattr("services.forwarder.main.ping_redis", down)
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1

    assert await run_pass(_NOW, sender=sender) == 1
    assert calls == 1
    async with session_factory() as session:
        event = await session.get(Event, event_id)
        assert event is not None
        assert event.processed_at is not None
