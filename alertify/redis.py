"""Shared Redis client. Empty REDIS_URL leaves Redis unused.

Callers get one process-wide client, or None when Redis is disabled.
Nothing here logs the URL, a password, a ping token, or a ping key.
"""

from redis.asyncio import Redis

from alertify.config import settings

_client: Redis | None = None
_blocking_client: Redis | None = None


def redis_enabled() -> bool:
    """True only when REDIS_URL is a non-empty string after stripping."""
    return bool(settings.redis_url.strip())


def _open_client(*, socket_timeout: float | None) -> Redis:
    return Redis.from_url(
        settings.redis_url.strip(),
        socket_connect_timeout=2,
        socket_timeout=socket_timeout,
    )


async def get_redis() -> Redis | None:
    """The shared async client, or None when Redis is disabled."""
    global _client
    if not redis_enabled():
        return None
    if _client is None:
        _client = _open_client(socket_timeout=2)
    return _client


async def get_blocking_redis() -> Redis | None:
    """A client whose read timeout is long enough for BRPOP.

    The shared client times out after 2 seconds so a dead Redis fails open.
    BRPOP waits longer than that, so it uses this client instead.
    """
    global _blocking_client
    if not redis_enabled():
        return None
    if _blocking_client is None:
        _blocking_client = _open_client(socket_timeout=None)
    return _blocking_client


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
    """Close the shared clients if any were opened."""
    global _client, _blocking_client
    if _client is not None:
        await _client.aclose()
        _client = None
    if _blocking_client is not None:
        await _blocking_client.aclose()
        _blocking_client = None
