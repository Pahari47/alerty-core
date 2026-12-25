"""Shared Redis client. Empty REDIS_URL leaves Redis unused.

Callers get one process-wide client, or None when Redis is disabled.
Nothing here logs the URL, a password, a ping token, or a ping key.
"""

from redis.asyncio import Redis

from alertify.config import settings

_client: Redis | None = None


def redis_enabled() -> bool:
    """True only when REDIS_URL is a non-empty string after stripping."""
    return bool(settings.redis_url.strip())


async def get_redis() -> Redis | None:
    """The shared async client, or None when Redis is disabled."""
    global _client
    if not redis_enabled():
        return None
    if _client is None:
        _client = Redis.from_url(
            settings.redis_url.strip(),
            socket_connect_timeout=2,
            socket_timeout=2,
        )
    return _client


async def ping_redis() -> bool:
    """True when Redis is enabled and answers PING. False otherwise."""
    client = await get_redis()
    if client is None:
        return False
    try:
        return bool(await client.ping())
    except Exception:
        # The exception text can include the URL, which may hold a password.
        return False


async def close_redis() -> None:
    """Close the shared client if one was opened."""
    global _client
    if _client is None:
        return
    await _client.aclose()
    _client = None
