"""Deliver unprocessed monitor alerts.

Run it from backend-alertify as:

./venv/bin/python -m services.forwarder.main
"""

import asyncio
import logging
import time
import uuid
from datetime import datetime, timezone

from alertify.config import settings
from alertify.db.models.delivery import Notification
from alertify.db.models.enums import NotificationStatus
from alertify.db.session import session_factory
from alertify.delivery_queue import (
    enqueue_event,
    enqueue_notification,
    enqueue_retry,
    move_due_retries,
    pending_notification_ids,
    pop_event_id,
    pop_notification_id,
    wait_event_id,
)
from alertify.locks import (
    acquire_lock,
    event_lock_key,
    notification_lock_key,
    release_lock,
)
from alertify.notifications import default_sender, deliver_by_id, deliver_one, enqueue_by_id, enqueue_one
from alertify.notifications.queue import Sender
from alertify.rebuild import rebuild_queues
from alertify.redis import ping_redis, redis_enabled

logger = logging.getLogger(__name__)

_EVENT_LOCK_TTL = 30
_NOTIFICATION_LOCK_TTL = 120
_BRPOP_SECONDS = 5
_REBUILD_SECONDS = 120


async def run_pass(
    now: datetime | None = None,
    sender: Sender | None = None,
    first_event_id: uuid.UUID | None = None,
) -> int:
    """Enqueue every waiting alert, then deliver every due notification.

    Uses the current UTC time when ``now`` is omitted. The real channel
    sender is used when ``sender`` is omitted. One event is enqueued and
    committed per transaction, then one notification is sent and committed
    per transaction. Returns how many deliveries finished, including those
    left pending for a later try. A failure rolls that session back and
    propagates. Does not sleep.

    When Redis is enabled and answers PING, this pass claims ids from Redis
    instead of scanning unprocessed events in Postgres. ``first_event_id`` is
    an id already taken with BRPOP; it is processed before the rest of the
    list so that wait cannot drop the alert.
    """
    moment = datetime.now(timezone.utc) if now is None else now
    chosen = default_sender if sender is None else sender
    if redis_enabled() and await ping_redis():
        try:
            return await _run_pass_redis(moment, chosen, first_event_id)
        except Exception:
            logger.warning("Redis delivery pass failed; using Postgres")
            if first_event_id is not None:
                await enqueue_event(first_event_id)
    elif first_event_id is not None:
        await enqueue_event(first_event_id)
    return await _run_pass_postgres(moment, chosen)


async def _run_pass_postgres(moment: datetime, sender: Sender) -> int:
    while True:
        async with session_factory() as session:
            try:
                event = await enqueue_one(session, moment)
                if event is None:
                    await session.rollback()
                    break
                await session.commit()
            except Exception:
                await session.rollback()
                raise
    finished_ids: list[uuid.UUID] = []
    while True:
        async with session_factory() as session:
            try:
                notification = await deliver_one(session, moment, sender=sender)
                if notification is None:
                    await session.rollback()
                    break
                notification_id = notification.id
                await session.commit()
            except Exception:
                await session.rollback()
                raise
        finished_ids.append(notification_id)
    _log_finished(finished_ids)
    return len(finished_ids)


async def _run_pass_redis(
    moment: datetime,
    sender: Sender,
    first_event_id: uuid.UUID | None = None,
) -> int:
    await move_due_retries(moment)
    skipped_events: list[uuid.UUID] = []
    if first_event_id is not None:
        if not await _enqueue_claimed_event(first_event_id, moment):
            skipped_events.append(first_event_id)
    while True:
        event_id = await pop_event_id()
        if event_id is None:
            break
        if not await _enqueue_claimed_event(event_id, moment):
            skipped_events.append(event_id)
    for event_id in skipped_events:
        await enqueue_event(event_id)

    finished_ids: list[uuid.UUID] = []
    skipped_notes: list[uuid.UUID] = []
    while True:
        notification_id = await pop_notification_id()
        if notification_id is None:
            break
        outcome = await _deliver_claimed(notification_id, moment, sender)
        if outcome == "skipped":
            skipped_notes.append(notification_id)
        elif outcome == "finished":
            finished_ids.append(notification_id)
    for notification_id in skipped_notes:
        await enqueue_notification(notification_id)
    _log_finished(finished_ids)
    return len(finished_ids)


async def _enqueue_claimed_event(event_id: uuid.UUID, moment: datetime) -> bool:
    """Return False when the lock is held so the id can be queued again."""
    key = event_lock_key(event_id)
    token = await acquire_lock(key, _EVENT_LOCK_TTL)
    if token is None:
        return False
    try:
        workspace_id = None
        async with session_factory() as session:
            try:
                event = await enqueue_by_id(session, event_id, moment)
                if event is None:
                    await session.rollback()
                    return True
                workspace_id = event.workspace_id
                await session.commit()
            except Exception:
                await session.rollback()
                raise
        if workspace_id is None:
            return True
        async with session_factory() as session:
            pending = await pending_notification_ids(session, event_id, workspace_id)
        for notification_id in pending:
            await enqueue_notification(notification_id)
        return True
    finally:
        await release_lock(key, token)


async def _deliver_claimed(
    notification_id: uuid.UUID,
    moment: datetime,
    sender: Sender,
) -> str:
    """Return finished, skipped, or ignored."""
    key = notification_lock_key(notification_id)
    token = await acquire_lock(key, _NOTIFICATION_LOCK_TTL)
    if token is None:
        return "skipped"
    try:
        async with session_factory() as session:
            try:
                notification = await deliver_by_id(
                    session,
                    notification_id,
                    moment,
                    sender=sender,
                )
                if notification is None:
                    await session.rollback()
                    await _requeue_if_waiting(notification_id, moment)
                    return "ignored"
                status = notification.status
                next_attempt_at = notification.next_attempt_at
                await session.commit()
            except Exception:
                await session.rollback()
                await enqueue_notification(notification_id)
                raise
        if status == NotificationStatus.PENDING.value and next_attempt_at is not None:
            await enqueue_retry(notification_id, next_attempt_at)
        return "finished"
    finally:
        await release_lock(key, token)


async def _requeue_if_waiting(notification_id: uuid.UUID, moment: datetime) -> None:
    async with session_factory() as session:
        notification = await session.get(Notification, notification_id)
        if notification is None:
            return
        if notification.status != NotificationStatus.PENDING.value:
            return
        due_at = notification.next_attempt_at
        if due_at is not None and due_at > moment:
            await enqueue_retry(notification_id, due_at)
        else:
            await enqueue_notification(notification_id)


def _log_finished(finished_ids: list[uuid.UUID]) -> None:
    if finished_ids:
        logger.info(
            "finished %s notification deliveries: %s",
            len(finished_ids),
            [str(notification_id) for notification_id in finished_ids],
        )


async def main() -> None:
    """Poll until the process is stopped.

    A pass that delivers logs the count and those notification ids. A pass
    that delivers nothing is silent. A failed pass is logged, then the loop
    sleeps and continues. Redis, when it answers PING, waits on the event
    list instead of the Postgres poll. Redis queues are rebuilt from
    Postgres on startup and every 120 seconds.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    await rebuild_queues()
    last_rebuild = time.monotonic()
    while True:
        try:
            now = time.monotonic()
            if now - last_rebuild >= _REBUILD_SECONDS:
                await rebuild_queues()
                last_rebuild = now
            if redis_enabled() and await ping_redis():
                waited = await wait_event_id(_BRPOP_SECONDS)
                await run_pass(first_event_id=waited)
            else:
                await run_pass()
                await asyncio.sleep(settings.forwarder_poll_seconds)
        except Exception:
            logger.exception("forwarder pass failed")
            await asyncio.sleep(settings.forwarder_poll_seconds)


if __name__ == "__main__":
    asyncio.run(main())
