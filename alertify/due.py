"""Due-monitor sorted set. Empty REDIS_URL leaves this unused.

``sync_due`` and ``remove_due`` run after a successful Postgres commit.
A Redis error is swallowed so the HTTP request still succeeds.
``rebuild_queues`` restores this set from Postgres. Nothing here logs a
ping token, ping key, or Redis URL.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime

from alertify.redis import get_redis, redis_enabled

DUE_KEY = "alerty:due"
_DUE_STATUSES = frozenset({"new", "up"})

logger = logging.getLogger(__name__)


async def sync_due(
    monitor_id: uuid.UUID,
    next_expected_at: datetime | None,
    status: str,
) -> None:
    """Add or refresh the due member, or remove it when the monitor is not due.

    Status ``new`` or ``up`` with a deadline is scored by that deadline's
    unix timestamp. Any other status, or a missing deadline, removes the
    member. Redis disabled is a no-op.
    """
    if not redis_enabled():
        return
    try:
        client = await get_redis()
        if client is None:
            return
        member = str(monitor_id)
        if status in _DUE_STATUSES and next_expected_at is not None:
            await client.zadd(DUE_KEY, {member: next_expected_at.timestamp()})
        else:
            await client.zrem(DUE_KEY, member)
    except Exception:
        logger.warning("Redis due set update failed")


async def remove_due(monitor_id: uuid.UUID) -> None:
    """Drop the member after the monitor row is gone. Redis disabled is a no-op."""
    if not redis_enabled():
        return
    try:
        client = await get_redis()
        if client is None:
            return
        await client.zrem(DUE_KEY, str(monitor_id))
    except Exception:
        logger.warning("Redis due set update failed")


async def list_due(now: datetime) -> list[uuid.UUID]:
    """Monitor ids whose due score is at or before ``now``. Redis errors propagate."""
    if not redis_enabled():
        return []
    client = await get_redis()
    if client is None:
        return []
    members = await client.zrangebyscore(DUE_KEY, "-inf", now.timestamp())
    ids: list[uuid.UUID] = []
    for member in members:
        text = member.decode() if isinstance(member, bytes) else str(member)
        ids.append(uuid.UUID(text))
    return ids
