"""In-memory token bucket.

One process, no Redis, and no database. ``allow`` does not log the key.
The same class limits ping secrets and other short-lived keys.
"""

import math
import time
from collections import OrderedDict
from collections.abc import Callable

_MAX_KEYS = 100_000
_IDLE_SECONDS = 10 * 60


class _Bucket:
    __slots__ = ("tokens", "updated_at", "touched_at")

    def __init__(self, tokens: float, now: float) -> None:
        self.tokens = tokens
        self.updated_at = now
        self.touched_at = now


class PingRateLimiter:
    """Token bucket keyed by an opaque string.

    Refill is an explicit tokens-per-second rate. ``per_minute`` is that
    rate times 60. Pass ``per_second`` for a budget that is not a whole
    number of tokens per minute, such as five per hour. Capacity is
    ``burst``. A new key starts full.

    When the map is at ``max_keys``, a new key is refused. An existing key
    is not evicted and is not refilled to full. A key that has not been
    touched for ``idle_seconds`` is removed and does not count toward the
    cap. Touch includes both allow and deny. A refused new key is not stored.
    """

    def __init__(
        self,
        *,
        per_minute: float = 60,
        burst: float = 10,
        per_second: float | None = None,
        max_keys: int = _MAX_KEYS,
        idle_seconds: float = _IDLE_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if per_second is None:
            self._rate = float(per_minute) / 60.0
        else:
            self._rate = float(per_second)
        self._capacity = float(burst)
        self._max_keys = max_keys
        self._idle_seconds = idle_seconds
        self._clock = time.monotonic if clock is None else clock
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()

    def allow(self, key: str) -> bool:
        """Take one token when the bucket has one. Never logs ``key``."""
        now = self._clock()
        self._expire_idle(now)
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= self._max_keys:
                return False
            bucket = _Bucket(self._capacity, now)
            self._buckets[key] = bucket
        else:
            self._refill(bucket, now)
            bucket.touched_at = now
            self._buckets.move_to_end(key)
        if bucket.tokens < 1:
            return False
        bucket.tokens -= 1
        return True

    def retry_after(self, key: str) -> int:
        """Seconds until ``key`` can take one token. At least 1 when denied.

        A key that was never stored, including one refused because the map
        is full, reports 1. This does not take a token and does not log
        ``key``.
        """
        now = self._clock()
        bucket = self._buckets.get(key)
        if bucket is None or self._rate <= 0:
            return 1
        self._refill(bucket, now)
        if bucket.tokens >= 1:
            return 1
        seconds = (1.0 - bucket.tokens) / self._rate
        return max(1, math.ceil(seconds - 1e-12))

    def _expire_idle(self, now: float) -> None:
        """Drop keys that have not been touched. The map is oldest-touch first."""
        stale: list[str] = []
        for key, bucket in self._buckets.items():
            if now - bucket.touched_at < self._idle_seconds:
                break
            stale.append(key)
        for key in stale:
            del self._buckets[key]

    def _refill(self, bucket: _Bucket, now: float) -> None:
        elapsed = now - bucket.updated_at
        if elapsed <= 0:
            return
        bucket.tokens = min(self._capacity, bucket.tokens + elapsed * self._rate)
        bucket.updated_at = now
