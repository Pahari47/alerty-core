"""Rebuild Redis queues from Postgres.

Call this on worker and forwarder startup, and every few minutes after.
Empty REDIS_URL or a Redis error leaves the process on the Postgres
fallback. Report and reminder lists are not rebuilt: the worker still
finds those workspaces in Postgres.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import select

from alertify.db.models.delivery import Event, Notification
from alertify.db.models.enums import EventType, MonitorStatus, NotificationStatus
from alertify.db.models.monitoring import Monitor
from alertify.db.session import session_factory
from alertify.delivery_queue import (
    RETRY_KEY,
    enqueue_event_once,
    enqueue_notification_once,
    enqueue_retry,
)
from alertify.due import DUE_KEY
from alertify.redis import get_redis, ping_redis, redis_enabled

logger = logging.getLogger(__name__)

_DUE = (MonitorStatus.NEW.value, MonitorStatus.UP.value)
_DELIVERABLE = (EventType.MONITOR_DOWN.value, EventType.MONITOR_RECOVERED.value)


async def rebuild_queues(now: datetime | None = None) -> None:
    """Restore alerty:due, alerty:events, alerty:notifications, and alerty:retry.

    Redis disabled or unreachable is a no-op. Duplicate event ids do not
    create a second alert because the forwarder is idempotent.
    """
    if not redis_enabled():
        return
    moment = datetime.now(timezone.utc) if now is None else now
    try:
        if not await ping_redis():
            return
        client = await get_redis()
        if client is None:
            return
        async with session_factory() as session:
            due_ids = await _rebuild_due(session, client)
            await _drop_stale_due(client, due_ids)
            await _rebuild_events(session)
            await _rebuild_notifications(session, client, moment)
    except Exception:
        logger.warning("Redis rebuild failed")


async def _rebuild_due(session, client) -> set[str]:
    rows = (
        await session.execute(
            select(Monitor.id, Monitor.next_expected_at).where(
                Monitor.status.in_(_DUE),
                Monitor.next_expected_at.is_not(None),
            )
        )
    ).all()
    due_ids: set[str] = set()
    mapping: dict[str, float] = {}
    for monitor_id, deadline in rows:
        if deadline is None:
            continue
        member = str(monitor_id)
        due_ids.add(member)
        mapping[member] = deadline.timestamp()
    if mapping:
        await client.zadd(DUE_KEY, mapping)
    return due_ids


async def _drop_stale_due(client, due_ids: set[str]) -> None:
    members = await client.zrange(DUE_KEY, 0, -1)
    stale: list[str] = []
    for member in members:
        text = member.decode() if isinstance(member, bytes) else str(member)
        if text not in due_ids:
            stale.append(text)
    if stale:
        await client.zrem(DUE_KEY, *stale)


async def _rebuild_events(session) -> None:
    already_queued = (
        select(Notification.id)
        .where(Notification.event_id == Event.id)
        .correlate(Event)
        .exists()
    )
    event_ids = (
        await session.scalars(
            select(Event.id).where(
                Event.type.in_(_DELIVERABLE),
                Event.processed_at.is_(None),
                ~already_queued,
            )
        )
    ).all()
    for event_id in event_ids:
        await enqueue_event_once(event_id)


async def _rebuild_notifications(session, client, now: datetime) -> None:
    rows = (
        await session.execute(
            select(
                Notification.id,
                Notification.next_attempt_at,
            ).where(Notification.status == NotificationStatus.PENDING.value)
        )
    ).all()
    for notification_id, next_attempt_at in rows:
        member = str(notification_id)
        if next_attempt_at is None or next_attempt_at <= now:
            await client.zrem(RETRY_KEY, member)
            await enqueue_notification_once(notification_id)
        else:
            await enqueue_retry(notification_id, next_attempt_at)
