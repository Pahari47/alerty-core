"""Redis ping rate limits. Empty REDIS_URL keeps the in-process buckets."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from alertify.config import settings
from alertify.pings.redis_limit import RedisRateLimiter, hash_limit_secret
from alertify.redis import close_redis, get_redis
from services.ingest.main import app as ingest_app

_LOCAL_REDIS_URL = "redis://127.0.0.1:6379/0"
_PREFIX = "ingest:rl:test:"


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


async def _flush_ingest_limits(client: Redis) -> None:
    """Delete ingest:rl:* only. Never FLUSHALL."""
    keys: list[bytes | str] = []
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
    await _flush_ingest_limits(client)
    try:
        yield client
    finally:
        await _flush_ingest_limits(client)
        await close_redis()


@pytest.fixture
async def ingest() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=ingest_app)
    async with AsyncClient(transport=transport, base_url="http://ingest") as client:
        yield client


async def test_two_limiter_instances_share_one_budget(
    redis_enabled_settings: Redis,
) -> None:
    first = RedisRateLimiter(prefix=_PREFIX, per_minute=60, burst=2)
    second = RedisRateLimiter(prefix=_PREFIX, per_minute=60, burst=2)
    assert await first.allow("shared") is True
    assert await second.allow("shared") is True
    assert await first.allow("shared") is False
    assert await second.retry_after("shared") >= 1


async def test_secret_keys_are_hashed(redis_enabled_settings: Redis) -> None:
    secret = "plain-ping-token-or-key-value"
    digest = hash_limit_secret(secret)
    limiter = RedisRateLimiter(prefix="ingest:rl:secret:", per_minute=60, burst=2)
    assert await limiter.allow(digest) is True

    stored = [
        key.decode() if isinstance(key, bytes) else str(key)
        async for key in redis_enabled_settings.scan_iter(match="ingest:rl:secret:*")
    ]
    assert f"ingest:rl:secret:{digest}" in stored
    assert all(secret not in key for key in stored)
    ttl = await redis_enabled_settings.ttl(f"ingest:rl:secret:{digest}")
    assert ttl > 0


async def test_redis_error_fails_open(
    redis_enabled_settings: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom() -> None:
        raise ConnectionError("redis unavailable")

    monkeypatch.setattr("alertify.pings.redis_limit.get_redis", boom)
    limiter = RedisRateLimiter(prefix=_PREFIX, per_minute=60, burst=1)
    assert await limiter.allow("any") is True
    assert await limiter.retry_after("any") == 1


async def test_ingest_redis_429_body_is_unchanged(
    ingest: AsyncClient,
    redis_enabled_settings: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ping_rate_limit_burst", 2)
    ingest_secret = RedisRateLimiter(
        prefix="ingest:rl:secret:",
        per_minute=settings.ping_rate_limit_per_minute,
        burst=2,
    )
    monkeypatch.setattr("services.ingest.main._redis_secret_limiter", ingest_secret)

    token = "redis-limit-token-0123456789abcdef"
    first = await ingest.post(f"/ping/{token}")
    second = await ingest.post(f"/ping/{token}")
    third = await ingest.post(f"/ping/{token}")
    assert first.status_code == 404
    assert second.status_code == 404
    assert third.status_code == 429
    assert third.text == "Too many pings\n"
    assert third.headers["content-type"].startswith("text/plain")
    assert int(third.headers["retry-after"]) >= 1

    digest = hash_limit_secret(token)
    stored = [
        key.decode() if isinstance(key, bytes) else str(key)
        async for key in redis_enabled_settings.scan_iter(match="ingest:rl:*")
    ]
    assert f"ingest:rl:secret:{digest}" in stored
    assert all(token not in key for key in stored)


async def test_ingest_redis_error_fails_open_and_does_not_429(
    ingest: AsyncClient,
    redis_enabled_settings: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom() -> None:
        raise ConnectionError("redis unavailable")

    monkeypatch.setattr("alertify.pings.redis_limit.get_redis", boom)
    token = "redis-fail-open-token-0123456789ab"
    response = await ingest.post(f"/ping/{token}")
    assert response.status_code == 404
    assert response.text == "Ping token not found\n"
