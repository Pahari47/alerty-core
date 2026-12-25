"""Redis wiring. Empty REDIS_URL leaves the client unused."""

from __future__ import annotations

import pytest
from redis.asyncio import Redis

from alertify.config import settings
from alertify.redis import close_redis, get_redis, ping_redis, redis_enabled

_LOCAL_REDIS_URL = "redis://127.0.0.1:6379/0"


async def test_empty_redis_url_disables_redis() -> None:
    assert settings.redis_url.strip() == ""
    assert redis_enabled() is False
    assert await get_redis() is None
    assert await ping_redis() is False


async def test_ping_when_local_redis_is_reachable(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = Redis.from_url(
        _LOCAL_REDIS_URL,
        socket_connect_timeout=1,
        socket_timeout=1,
    )
    try:
        await probe.ping()
    except Exception:
        pytest.skip("Redis is not reachable at redis://127.0.0.1:6379/0")
    finally:
        await probe.aclose()

    monkeypatch.setattr(settings, "redis_url", _LOCAL_REDIS_URL)
    await close_redis()
    try:
        assert redis_enabled() is True
        client = await get_redis()
        assert client is not None
        assert await ping_redis() is True
    finally:
        await close_redis()
