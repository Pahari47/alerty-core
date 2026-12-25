"""Redis delivery lists. Empty REDIS_URL leaves this unused.

Producers LPUSH event ids after Postgres commit. Duplicate ids are allowed.
Consumers must be idempotent. Redis errors after commit are swallowed.
Nothing here logs a ping token, ping key, or Redis URL.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.delivery import Event, Notification
from alertify.db.models.enums import EventType, NotificationStatus
from alertify.db.models.monitoring import Monitor
from alertify.redis import get_redis, redis_enabled

EVENTS_KEY = "alerty:events"
NOTIFICATIONS_KEY = "alerty:notifications"
RETRY_KEY = "alerty:retry"
_DELIVERABLE = (EventType.MONITOR_DOWN.value, EventType.MONITOR_RECOVERED.value)

logger = logging.getLogger(__name__)


async def enqueue_event(event_id: uuid.UUID) -> None:
    """LPUSH one event id. Redis disabled or a Redis error is a no-op."""
    await _lpush(EVENTS_KEY, event_id)


async def enqueue_notification(notification_id: uuid.UUID) -> None:
    """LPUSH one notification id. Redis disabled or a Redis error is a no-op."""
    await _lpush(NOTIFICATIONS_KEY, notification_id)


async def enqueue_retry(notification_id: uuid.UUID, next_attempt_at: datetime) -> None:
    """Score one notification id by its next attempt. Errors are swallowed."""
    if not redis_enabled():
        return
    try:
        client = await get_redis()
        if client is None:
            return
        await client.zadd(RETRY_KEY, {str(notification_id): next_attempt_at.timestamp()})
    except Exception:
        logger.warning("Redis delivery enqueue failed")


async def pop_event_id() -> uuid.UUID | None:
    """RPOP one event id. None when the list is empty."""
    return await _rpop(EVENTS_KEY)


async def pop_notification_id() -> uuid.UUID | None:
    """RPOP one notification id. None when the list is empty."""
    return await _rpop(NOTIFICATIONS_KEY)


async def wait_event_id(timeout_seconds: int) -> uuid.UUID | None:
    """BRPOP one event id. None when the timeout expires."""
    if timeout_seconds < 1:
        raise ValueError("timeout_seconds must be at least 1")
    if not redis_enabled():
        return None
    client = await get_redis()
    if client is None:
        return None
    item = await client.brpop(EVENTS_KEY, timeout=timeout_seconds)
    if item is None:
        return None
    return _as_uuid(item[1])


async def move_due_retries(now: datetime) -> int:
    """Push due retry ids back onto the notification list. Returns how many moved."""
    if not redis_enabled():
        return 0
    client = await get_redis()
    if client is None:
        return 0
    members = await client.zrangebyscore(RETRY_KEY, "-inf", now.timestamp())
    moved = 0
    for member in members:
        notification_id = _as_uuid(member)
        removed = await client.zrem(RETRY_KEY, str(notification_id))
        if removed:
            await client.lpush(NOTIFICATIONS_KEY, str(notification_id))
            moved += 1
    return moved


async def publish_unprocessed_alerts(session: AsyncSession, monitor_id: uuid.UUID) -> None:
    """LPUSH unprocessed down or recovered events for this monitor.

    Call after the ping or mark-down commit. Redis errors are swallowed.
    """
    if not redis_enabled():
        return
    try:
        monitor = await session.get(Monitor, monitor_id)
        if monitor is None:
            return
        event_ids = (
            await session.scalars(
                select(Event.id).where(
                    Event.workspace_id == monitor.workspace_id,
                    Event.monitor_id == monitor.id,
                    Event.type.in_(_DELIVERABLE),
                    Event.processed_at.is_(None),
                )
            )
        ).all()
        for event_id in event_ids:
            await enqueue_event(event_id)
    except Exception:
        logger.warning("Redis delivery enqueue failed")


async def pending_notification_ids(
    session: AsyncSession,
    event_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> list[uuid.UUID]:
    """Pending notification ids for one event in this workspace."""
    rows = (
        await session.scalars(
            select(Notification.id).where(
                Notification.workspace_id == workspace_id,
                Notification.event_id == event_id,
                Notification.status == NotificationStatus.PENDING.value,
            )
        )
    ).all()
    return list(rows)


async def _lpush(key: str, row_id: uuid.UUID) -> None:
    if not redis_enabled():
        return
    try:
        client = await get_redis()
        if client is None:
            return
        await client.lpush(key, str(row_id))
    except Exception:
        logger.warning("Redis delivery enqueue failed")


async def _rpop(key: str) -> uuid.UUID | None:
    if not redis_enabled():
        return None
    client = await get_redis()
    if client is None:
        return None
    raw = await client.rpop(key)
    if raw is None:
        return None
    return _as_uuid(raw)


def _as_uuid(value: object) -> uuid.UUID:
    text = value.decode() if isinstance(value, bytes) else str(value)
    return uuid.UUID(text)
