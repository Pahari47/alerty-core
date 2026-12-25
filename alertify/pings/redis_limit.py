"""Redis token bucket shared by every ingest process.

``allow`` and ``retry_after`` do not log the key. A Redis error fails open:
``allow`` returns True and ``retry_after`` returns 1. Idle keys expire.
The in-process ``max_keys`` refusal does not apply.
"""

from __future__ import annotations

import hashlib

from alertify.redis import get_redis

_IDLE_SECONDS = 10 * 60

# Refill from Redis TIME, then take one token or only report wait.
# KEYS[1] bucket. ARGV: rate, capacity, ttl, take (1) or peek (0).
_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local capacity = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local take = tonumber(ARGV[4])

local now_parts = redis.call('TIME')
local now = tonumber(now_parts[1]) + (tonumber(now_parts[2]) / 1000000)

local stored = redis.call('HMGET', key, 'tokens', 'updated_at')
local tokens = tonumber(stored[1])
local updated_at = tonumber(stored[2])

if tokens == nil or updated_at == nil then
  tokens = capacity
  updated_at = now
else
  local elapsed = now - updated_at
  if elapsed > 0 then
    tokens = math.min(capacity, tokens + (elapsed * rate))
    updated_at = now
  end
end

local allowed = 1
if take == 1 then
  if tokens < 1 then
    allowed = 0
  else
    tokens = tokens - 1
  end
  redis.call('HSET', key, 'tokens', tostring(tokens), 'updated_at', tostring(updated_at))
  redis.call('EXPIRE', key, ttl)
end

local retry_after = 1
if tokens < 1 and rate > 0 then
  retry_after = math.ceil((1 - tokens) / rate)
  if retry_after < 1 then
    retry_after = 1
  end
end

return {allowed, retry_after}
"""


def hash_limit_secret(secret: str) -> str:
    """SHA-256 hex of a ping token or ping key. The raw secret is not returned."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


class RedisRateLimiter:
    """Token bucket stored in Redis. Two instances share one budget per key."""

    def __init__(
        self,
        *,
        redis_key: str | None = None,
        prefix: str = "",
        per_minute: float = 60,
        burst: float = 10,
        idle_seconds: int = _IDLE_SECONDS,
    ) -> None:
        if redis_key is None and not prefix:
            raise ValueError("redis_key or prefix is required")
        self._redis_key = redis_key
        self._prefix = prefix
        self._rate = float(per_minute) / 60.0
        self._capacity = float(burst)
        self._idle_seconds = int(idle_seconds)

    def bucket_key(self, key: str) -> str:
        """The Redis key for this bucket. Callers must not log a secret key."""
        if self._redis_key is not None:
            return self._redis_key
        return f"{self._prefix}{key}"

    async def allow(self, key: str) -> bool:
        """Take one token when the bucket has one. Fail open on a Redis error."""
        result = await self._eval(key, take=True)
        if result is None:
            return True
        return int(result[0]) == 1

    async def retry_after(self, key: str) -> int:
        """Seconds until ``key`` can take one token. At least 1. Fail open as 1."""
        result = await self._eval(key, take=False)
        if result is None:
            return 1
        return max(1, int(result[1]))

    async def _eval(self, key: str, *, take: bool) -> list[object] | None:
        try:
            client = await get_redis()
            if client is None:
                return None
            raw = await client.eval(
                _LUA,
                1,
                self.bucket_key(key),
                str(self._rate),
                str(self._capacity),
                str(self._idle_seconds),
                "1" if take else "0",
            )
        except Exception:
            # The exception text can include the Redis URL or the bucket key.
            return None
        if not isinstance(raw, (list, tuple)) or len(raw) < 2:
            return None
        return [raw[0], raw[1]]
