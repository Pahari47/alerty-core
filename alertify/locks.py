"""Redis locks. Empty REDIS_URL leaves these unused.

Acquire is SET key token NX EX ttl. Release deletes the key only when the
token still matches. Nothing here logs the token or a Redis URL.
"""

from __future__ import annotations

import secrets
import uuid

from alertify.redis import get_redis, redis_enabled

MONITOR_LOCK_TTL = 30
SMTP_LOCK_TTL = 120

_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""

_RENEW = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""


def monitor_lock_key(monitor_id: uuid.UUID) -> str:
    return f"alerty:lock:monitor:{monitor_id}"


def report_lock_key(workspace_id: uuid.UUID) -> str:
    return f"alerty:lock:report:{workspace_id}"


def reminder_lock_key(workspace_id: uuid.UUID) -> str:
    return f"alerty:lock:reminder:{workspace_id}"


def event_lock_key(event_id: uuid.UUID) -> str:
    return f"alerty:lock:event:{event_id}"


def notification_lock_key(notification_id: uuid.UUID) -> str:
    return f"alerty:lock:notification:{notification_id}"


async def acquire_lock(key: str, ttl_seconds: int) -> str | None:
    """Take the lock. Returns the token, or None when the key is already held."""
    if ttl_seconds < 1:
        raise ValueError("ttl_seconds must be at least 1")
    if not redis_enabled():
        return None
    client = await get_redis()
    if client is None:
        return None
    token = secrets.token_hex(16)
    stored = await client.set(key, token, nx=True, ex=ttl_seconds)
    if stored:
        return token
    return None


async def release_lock(key: str, token: str) -> None:
    """Drop the lock only when ``token`` still owns it."""
    if not redis_enabled():
        return
    client = await get_redis()
    if client is None:
        return
    await client.eval(_RELEASE, 1, key, token)


async def renew_lock(key: str, token: str, ttl_seconds: int) -> bool:
    """Extend the TTL only when ``token`` still owns the lock."""
    if ttl_seconds < 1:
        raise ValueError("ttl_seconds must be at least 1")
    if not redis_enabled():
        return False
    client = await get_redis()
    if client is None:
        return False
    renewed = await client.eval(_RENEW, 1, key, token, str(ttl_seconds))
    return int(renewed) == 1
