"""Redis due-monitor set. Empty REDIS_URL leaves the set unused."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from alertify.config import settings
from alertify.db.models.monitoring import Monitor
from alertify.db.session import session_factory
from alertify.due import DUE_KEY
from alertify.redis import close_redis, get_redis
from services.ingest.main import app as ingest_app
from tests.conftest import confirm_signup

_LOCAL_REDIS_URL = "redis://127.0.0.1:6379/0"
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_CRON = {"type": "cron", "expression": "0 9 * * 1-5", "timezone": "America/New_York"}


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


async def _flush_due_keys(client: Redis) -> None:
    """Delete alerty:* and ingest:rl:* only. Never FLUSHALL."""
    keys: list[bytes | str] = []
    async for key in client.scan_iter(match="alerty:*"):
        keys.append(key)
    async for key in client.scan_iter(match="ingest:rl:*"):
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
    await _flush_due_keys(client)
    try:
        yield client
    finally:
        await _flush_due_keys(client)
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


async def _create(
    client: AsyncClient,
    *,
    schedule: dict[str, object] | None = None,
    only_post: bool = False,
) -> dict[str, object]:
    response = await client.post(
        "/v1/monitors",
        json={
            "name": "Nightly backup",
            "grace_period_seconds": 300,
            "schedule": _INTERVAL if schedule is None else schedule,
            "only_post": only_post,
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


async def _score(client: Redis, monitor_id: str) -> float | None:
    raw = await client.zscore(DUE_KEY, monitor_id)
    if raw is None:
        return None
    return float(raw)


async def _deadline(monitor_id: str) -> datetime:
    async with session_factory() as session:
        monitor = await session.get(Monitor, uuid.UUID(monitor_id))
        assert monitor is not None
        assert monitor.next_expected_at is not None
        return monitor.next_expected_at


async def test_create_cron_monitor_adds_the_due_member(
    client: AsyncClient,
    redis_enabled_settings: Redis,
) -> None:
    await _signup(client, "due-create@example.com")
    created = await _create(client, schedule=_CRON)
    monitor_id = str(created["id"])
    deadline = await _deadline(monitor_id)
    score = await _score(redis_enabled_settings, monitor_id)
    assert score == pytest.approx(deadline.timestamp())


async def test_success_ping_adds_or_moves_the_due_score(
    client: AsyncClient,
    ingest: AsyncClient,
    redis_enabled_settings: Redis,
) -> None:
    await _signup(client, "due-success@example.com")
    created = await _create(client)
    monitor_id = str(created["id"])
    token = str(created["ping_token"])
    assert await _score(redis_enabled_settings, monitor_id) is None

    first = await ingest.post(f"/ping/{token}")
    assert first.status_code == 200
    first_deadline = await _deadline(monitor_id)
    first_score = await _score(redis_enabled_settings, monitor_id)
    assert first_score == pytest.approx(first_deadline.timestamp())

    second = await ingest.post(f"/ping/{token}")
    assert second.status_code == 200
    second_deadline = await _deadline(monitor_id)
    second_score = await _score(redis_enabled_settings, monitor_id)
    assert second_score == pytest.approx(second_deadline.timestamp())
    assert second_deadline >= first_deadline


async def test_fail_ping_removes_the_due_member(
    client: AsyncClient,
    ingest: AsyncClient,
    redis_enabled_settings: Redis,
) -> None:
    await _signup(client, "due-fail@example.com")
    created = await _create(client)
    monitor_id = str(created["id"])
    token = str(created["ping_token"])
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    assert await _score(redis_enabled_settings, monitor_id) is not None

    failed = await ingest.post(f"/ping/{token}/fail")
    assert failed.status_code == 200
    assert await _score(redis_enabled_settings, monitor_id) is None


async def test_pause_removes_the_due_member(
    client: AsyncClient,
    ingest: AsyncClient,
    redis_enabled_settings: Redis,
) -> None:
    await _signup(client, "due-pause@example.com")
    created = await _create(client)
    monitor_id = str(created["id"])
    token = str(created["ping_token"])
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    assert await _score(redis_enabled_settings, monitor_id) is not None

    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
    assert await _score(redis_enabled_settings, monitor_id) is None


async def test_delete_removes_the_due_member(
    client: AsyncClient,
    redis_enabled_settings: Redis,
) -> None:
    await _signup(client, "due-delete@example.com")
    created = await _create(client, schedule=_CRON)
    monitor_id = str(created["id"])
    assert await _score(redis_enabled_settings, monitor_id) is not None

    deleted = await client.delete(f"/v1/monitors/{monitor_id}")
    assert deleted.status_code == 204
    assert await _score(redis_enabled_settings, monitor_id) is None


async def test_redis_down_after_commit_does_not_fail_the_request(
    client: AsyncClient,
    ingest: AsyncClient,
    redis_enabled_settings: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _signup(client, "due-down@example.com")

    async def boom() -> None:
        raise ConnectionError("redis unavailable")

    monkeypatch.setattr("alertify.due.get_redis", boom)
    created = await _create(client, schedule=_CRON)
    monitor_id = str(created["id"])
    token = str(created["ping_token"])
    pinged = await ingest.post(f"/ping/{token}")
    assert pinged.status_code == 200
    assert pinged.text == "ok\n"
    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
