"""Worker Redis due claims and locks. Empty REDIS_URL keeps the Postgres scan."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone

import pytest
from redis.asyncio import Redis

from alertify.auth.service import signup
from alertify.config import settings
from alertify.db.models.monitoring import Monitor
from alertify.db.session import session_factory
from alertify.due import DUE_KEY, sync_due
from alertify.locks import acquire_lock, monitor_lock_key, release_lock
from alertify.monitors import create_monitor
from alertify.redis import close_redis, get_redis
from services.worker.main import run_pass

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_FROZEN_NOW = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
_PASS_NOW = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
_DEADLINE = datetime(2026, 3, 13, 14, 35, tzinfo=UTC)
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


async def _overdue_monitor(email: str) -> uuid.UUID:
    async with session_factory() as session:
        created = await signup(session, "Ada", email, _PASSWORD)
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


async def _status(monitor_id: uuid.UUID) -> str:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        return monitor.status


async def test_redis_worker_marks_an_overdue_due_member_down(
    redis_enabled_settings: Redis,
) -> None:
    monitor_id = await _overdue_monitor("worker-redis-due@example.com")
    await sync_due(monitor_id, _DEADLINE, "up")
    assert await redis_enabled_settings.zscore(DUE_KEY, str(monitor_id)) is not None

    assert await run_pass(_PASS_NOW) == 1
    assert await _status(monitor_id) == "down"
    assert await redis_enabled_settings.zscore(DUE_KEY, str(monitor_id)) is None


async def test_second_lock_holder_cannot_mark_the_same_monitor(
    redis_enabled_settings: Redis,
) -> None:
    monitor_id = await _overdue_monitor("worker-redis-lock@example.com")
    await sync_due(monitor_id, _DEADLINE, "up")
    key = monitor_lock_key(monitor_id)
    token = await acquire_lock(key, 30)
    assert token is not None
    try:
        assert await run_pass(_PASS_NOW) == 0
        assert await _status(monitor_id) == "up"
    finally:
        await release_lock(key, token)

    assert await run_pass(_PASS_NOW) == 1
    assert await _status(monitor_id) == "down"


async def test_redis_down_falls_back_to_postgres_scan(
    redis_enabled_settings: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor_id = await _overdue_monitor("worker-redis-down@example.com")

    async def down() -> bool:
        return False

    monkeypatch.setattr("services.worker.main.ping_redis", down)
    assert await run_pass(_PASS_NOW) == 1
    assert await _status(monitor_id) == "down"
