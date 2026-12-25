"""Redis delivery lists. Empty REDIS_URL leaves this unused.

Producers LPUSH event ids after Postgres commit. Duplicate ids are allowed.
Consumers must be idempotent. Redis errors after commit are swallowed.
``alerty:events:queued`` and ``alerty:notifications:queued`` record ids
already on those lists so rebuild does not grow the lists without bound.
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
from alertify.redis import get_blocking_redis, get_redis, redis_enabled

EVENTS_KEY = "alerty:events"
NOTIFICATIONS_KEY = "alerty:notifications"
RETRY_KEY = "alerty:retry"
# Sets track ids already on the matching list so rebuild does not LPUSH the
# same id again and grow the list without bound. Consumers stay idempotent
# if a duplicate id is still delivered.
EVENTS_QUEUED_KEY = "alerty:events:queued"
NOTIFICATIONS_QUEUED_KEY = "alerty:notifications:queued"
_DELIVERABLE = (EventType.MONITOR_DOWN.value, EventType.MONITOR_RECOVERED.value)

logger = logging.getLogger(__name__)


async def enqueue_event(event_id: uuid.UUID) -> None:
    """LPUSH one event id. Redis disabled or a Redis error is a no-op."""
    await _lpush(EVENTS_KEY, EVENTS_QUEUED_KEY, event_id)


async def enqueue_notification(notification_id: uuid.UUID) -> None:
    """LPUSH one notification id. Redis disabled or a Redis error is a no-op."""
    await _lpush(NOTIFICATIONS_KEY, NOTIFICATIONS_QUEUED_KEY, notification_id)


async def enqueue_event_once(event_id: uuid.UUID) -> None:
    """LPUSH the event id only when it is not already marked queued."""
    await _lpush_once(EVENTS_KEY, EVENTS_QUEUED_KEY, event_id)


async def enqueue_notification_once(notification_id: uuid.UUID) -> None:
    """LPUSH the notification id only when it is not already marked queued."""
    await _lpush_once(NOTIFICATIONS_KEY, NOTIFICATIONS_QUEUED_KEY, notification_id)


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
    return await _rpop(EVENTS_KEY, EVENTS_QUEUED_KEY)


async def pop_notification_id() -> uuid.UUID | None:
    """RPOP one notification id. None when the list is empty."""
    return await _rpop(NOTIFICATIONS_KEY, NOTIFICATIONS_QUEUED_KEY)


async def wait_event_id(timeout_seconds: int) -> uuid.UUID | None:
    """BRPOP one event id. None when the timeout expires."""
    if timeout_seconds < 1:
        raise ValueError("timeout_seconds must be at least 1")
    if not redis_enabled():
        return None
    client = await get_blocking_redis()
    if client is None:
        return None
    item = await client.brpop(EVENTS_KEY, timeout=timeout_seconds)
    if item is None:
        return None
    event_id = _as_uuid(item[1])
    await client.srem(EVENTS_QUEUED_KEY, str(event_id))
    return event_id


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
            await client.sadd(NOTIFICATIONS_QUEUED_KEY, str(notification_id))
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


async def _lpush(key: str, queued_key: str, row_id: uuid.UUID) -> None:
    if not redis_enabled():
        return
    try:
        client = await get_redis()
        if client is None:
            return
        member = str(row_id)
        await client.sadd(queued_key, member)
        await client.lpush(key, member)
    except Exception:
        logger.warning("Redis delivery enqueue failed")


async def _lpush_once(key: str, queued_key: str, row_id: uuid.UUID) -> None:
    if not redis_enabled():
        return
    client = await get_redis()
    if client is None:
        return
    member = str(row_id)
    # List membership is the source of truth. A set entry without a list
    # member must not hide a missing id after a crash between SADD and LPUSH.
    if await client.lpos(key, member) is not None:
        await client.sadd(queued_key, member)
        return
    await client.sadd(queued_key, member)
    await client.lpush(key, member)


async def _rpop(key: str, queued_key: str) -> uuid.UUID | None:
    if not redis_enabled():
        return None
    client = await get_redis()
    if client is None:
        return None
    raw = await client.rpop(key)
    if raw is None:
        return None
    row_id = _as_uuid(raw)
    await client.srem(queued_key, str(row_id))
    return row_id


def _as_uuid(value: object) -> uuid.UUID:
    text = value.decode() if isinstance(value, bytes) else str(value)
    return uuid.UUID(text)
