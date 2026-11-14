"""In-memory token bucket for ping ingest.

One process, no Redis, and no database. ``allow`` does not log the key.
"""

import time
from collections import OrderedDict
from collections.abc import Callable

_MAX_KEYS = 100_000


class _Bucket:
    __slots__ = ("tokens", "updated_at")

    def __init__(self, tokens: float, updated_at: float) -> None:
        self.tokens = tokens
        self.updated_at = updated_at


class PingRateLimiter:
    """Token bucket keyed by ping token.

    Refill is ``per_minute / 60`` tokens per second. Capacity is ``burst``.
    A new key starts full. The map keeps the most recently seen keys.
    """

    def __init__(
        self,
        *,
        per_minute: int = 60,
        burst: int = 10,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._rate = per_minute / 60
        self._capacity = float(burst)
        self._clock = time.monotonic if clock is None else clock
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()

    def allow(self, key: str) -> bool:
        """Take one token when the bucket has one. Never logs ``key``."""
        now = self._clock()
        bucket = self._buckets.get(key)
        if bucket is None:
            # Drop the oldest key only when inserting a new one past the cap.
            if len(self._buckets) >= _MAX_KEYS:
                self._buckets.popitem(last=False)
            bucket = _Bucket(self._capacity, now)
            self._buckets[key] = bucket
        else:
            self._refill(bucket, now)
            self._buckets.move_to_end(key)
        if bucket.tokens < 1:
            return False
        bucket.tokens -= 1
        return True

    def _refill(self, bucket: _Bucket, now: float) -> None:
        elapsed = now - bucket.updated_at
        if elapsed <= 0:
            return
        bucket.tokens = min(self._capacity, bucket.tokens + elapsed * self._rate)
        bucket.updated_at = now
