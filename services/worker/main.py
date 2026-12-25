"""Missed-ping detector, workspace report sender, and down-reminder sender.

Run it from backend-alertify as:

./venv/bin/python -m services.worker.main
"""

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

from alertify.checks import mark_if_due, mark_one_overdue
from alertify.config import settings
from alertify.db.session import engine, session_factory
from alertify.delivery_queue import publish_unprocessed_alerts
from alertify.due import list_due, remove_due, sync_due
from alertify.locks import (
    MONITOR_LOCK_TTL,
    SMTP_LOCK_TTL,
    acquire_lock,
    monitor_lock_key,
    release_lock,
    reminder_lock_key,
    renew_lock,
    report_lock_key,
)
from alertify.notifications.transport import Transport, default_transport
from alertify.rebuild import rebuild_queues
from alertify.redis import ping_redis, redis_enabled
from alertify.reminders import (
    claim_due_reminder,
    record_reminder_sent,
    release_reminder_lock,
    try_reminder_lock,
)
from alertify.reports import (
    claim_due_report,
    record_report_sent,
    release_report_lock,
    try_report_lock,
)

logger = logging.getLogger(__name__)
_REBUILD_SECONDS = 120


async def run_pass(now: datetime | None = None) -> int:
    """Mark every monitor that is overdue at ``now``.

    Uses the current UTC time when ``now`` is omitted. One monitor is claimed,
    marked, and committed per transaction. Returns how many were marked.
    A failure rolls that session back and propagates. Does not sleep.
    """
    moment = datetime.now(timezone.utc) if now is None else now
    if redis_enabled() and await ping_redis():
        try:
            return await _run_pass_redis(moment)
        except Exception:
            logger.warning("Redis due scan failed; using Postgres")
    return await _run_pass_postgres(moment)


async def _run_pass_postgres(moment: datetime) -> int:
    marked_ids: list[uuid.UUID] = []
    while True:
        async with session_factory() as session:
            try:
                monitor = await mark_one_overdue(session, moment)
                if monitor is None:
                    await session.rollback()
                    break
                monitor_id = monitor.id
                await session.commit()
            except Exception:
                await session.rollback()
                raise
        await _publish_alerts(monitor_id)
        marked_ids.append(monitor_id)
    _log_marked(marked_ids)
    return len(marked_ids)


async def _run_pass_redis(moment: datetime) -> int:
    """Claim due ids from Redis, confirm in Postgres, then mark down."""
    marked_ids: list[uuid.UUID] = []
    for monitor_id in await list_due(moment):
        key = monitor_lock_key(monitor_id)
        token = await acquire_lock(key, MONITOR_LOCK_TTL)
        if token is None:
            continue
        try:
            marked = await _mark_claimed(monitor_id, moment)
        finally:
            await release_lock(key, token)
        if marked:
            marked_ids.append(monitor_id)
    _log_marked(marked_ids)
    return len(marked_ids)


async def _mark_claimed(monitor_id: uuid.UUID, moment: datetime) -> bool:
    async with session_factory() as session:
        try:
            monitor, marked = await mark_if_due(session, monitor_id, moment)
            if marked:
                await session.commit()
            else:
                await session.rollback()
        except Exception:
            await session.rollback()
            raise
    if monitor is None:
        await remove_due(monitor_id)
        return False
    await sync_due(monitor.id, monitor.next_expected_at, monitor.status)
    if marked:
        await _publish_alerts(monitor.id)
    return marked


async def _publish_alerts(monitor_id: uuid.UUID) -> None:
    """LPUSH the down event after commit. Redis errors do not undo the mark."""
    if not redis_enabled():
        return
    try:
        async with session_factory() as session:
            await publish_unprocessed_alerts(session, monitor_id)
    except Exception:
        return


def _log_marked(marked_ids: list[uuid.UUID]) -> None:
    if marked_ids:
        logger.info(
            "marked %s monitors down: %s",
            len(marked_ids),
            [str(monitor_id) for monitor_id in marked_ids],
        )


def _smtp_configured() -> bool:
    return bool(settings.smtp_host.strip() and settings.smtp_from.strip())


async def run_report_pass(
    now: datetime | None = None,
    transport: Transport | None = None,
) -> int:
    """Send at most one due workspace report.

    Uses the current UTC time when ``now`` is omitted. The process SMTP
    transport is used when ``transport`` is omitted. Workspaces with no
    monitors, and workspaces with no owner, are skipped and do not advance
    ``report_sent_period``. The row lock is released before SMTP. The period
    is recorded only after the send returns. A send error leaves the period
    unsent. When SMTP is not configured, the workspace id is logged and this
    pass sends nothing. Does not sleep.
    """
    moment = datetime.now(timezone.utc) if now is None else now
    sender = default_transport if transport is None else transport
    exclude: set[uuid.UUID] = set()
    while True:
        async with session_factory() as session:
            try:
                claimed = await claim_due_report(session, moment, exclude=exclude)
            except Exception:
                await session.rollback()
                raise
            if claimed is None:
                await session.rollback()
                return 0
            exclude.add(claimed.workspace_id)
            email = claimed.email
            if email is None:
                await session.rollback()
                continue
            outcome = await _send_with_lock(
                session,
                email,
                sender,
                redis_key=report_lock_key(email.workspace_id),
                advisory_try=try_report_lock,
                advisory_release=release_report_lock,
                send=_send_claimed_body,
            )
            if outcome == "sent":
                return 1
            if outcome == "unconfigured":
                return 0


async def _send_claimed_body(session, email, sender: Transport) -> str:
    """Release the row lock, send, then record. Returns sent, failed, or unconfigured."""
    try:
        await session.commit()
        if not _smtp_configured():
            logger.warning(
                "workspace report left unsent because smtp is not configured workspace_id=%s",
                email.workspace_id,
            )
            return "unconfigured"
        await sender.send_mail(
            host=settings.smtp_host.strip(),
            port=settings.smtp_port,
            username=settings.smtp_username,
            password=settings.smtp_password,
            sender=settings.smtp_from.strip(),
            recipient=email.recipient,
            subject=email.subject,
            body=email.body,
            html=email.html,
            starttls=settings.smtp_starttls,
        )
        async with session_factory() as record_session:
            await record_report_sent(
                record_session,
                email.workspace_id,
                email.period_key,
            )
            await record_session.commit()
    except Exception:
        await session.rollback()
        logger.exception(
            "workspace report send failed workspace_id=%s",
            email.workspace_id,
        )
        return "failed"
    logger.info(
        "sent workspace report workspace_id=%s period=%s",
        email.workspace_id,
        email.period_key,
    )
    return "sent"


async def run_reminder_pass(
    now: datetime | None = None,
    transport: Transport | None = None,
) -> int:
    """Send at most one due down reminder.

    Uses the current UTC time when ``now`` is omitted. The process SMTP
    transport is used when ``transport`` is omitted. Workspaces that are not
    due, have nothing down, or have no owner are skipped and do not advance
    ``reminder_sent_at``. A skip does not use up the one send. The row lock
    is released before SMTP. The timestamp is the pass time, and it is
    recorded only after the send returns. A send error leaves the timestamp
    unchanged. When SMTP is not configured, the workspace id is logged and
    this pass sends nothing. Does not sleep. Writes no event, notification,
    or channel row.
    """
    moment = datetime.now(timezone.utc) if now is None else now
    sender = default_transport if transport is None else transport
    exclude: set[uuid.UUID] = set()
    while True:
        async with session_factory() as session:
            try:
                claimed = await claim_due_reminder(session, moment, exclude=exclude)
            except Exception:
                await session.rollback()
                raise
            if claimed is None:
                await session.rollback()
                return 0
            exclude.add(claimed.workspace_id)
            email = claimed.email
            if email is None:
                await session.rollback()
                continue
            outcome = await _send_with_lock(
                session,
                email,
                sender,
                redis_key=reminder_lock_key(email.workspace_id),
                advisory_try=try_reminder_lock,
                advisory_release=release_reminder_lock,
                send=_send_reminder_body,
            )
            if outcome == "sent":
                return 1
            if outcome == "unconfigured":
                return 0


async def _send_reminder_body(session, email, sender: Transport) -> str:
    """Release the row lock, send, then record. Returns sent, failed, or unconfigured."""
    try:
        await session.commit()
        if not _smtp_configured():
            logger.warning(
                "down reminder left unsent because smtp is not configured workspace_id=%s",
                email.workspace_id,
            )
            return "unconfigured"
        await sender.send_mail(
            host=settings.smtp_host.strip(),
            port=settings.smtp_port,
            username=settings.smtp_username,
            password=settings.smtp_password,
            sender=settings.smtp_from.strip(),
            recipient=email.recipient,
            subject=email.subject,
            body=email.body,
            html=email.html,
            starttls=settings.smtp_starttls,
        )
        async with session_factory() as record_session:
            await record_reminder_sent(
                record_session,
                email.workspace_id,
                email.sent_at,
            )
            await record_session.commit()
    except Exception:
        await session.rollback()
        logger.exception(
            "down reminder send failed workspace_id=%s",
            email.workspace_id,
        )
        return "failed"
    logger.info(
        "sent down reminder workspace_id=%s",
        email.workspace_id,
    )
    return "sent"


async def _send_with_lock(
    session,
    email,
    sender: Transport,
    *,
    redis_key: str,
    advisory_try: Callable[..., Awaitable[bool]],
    advisory_release: Callable[..., Awaitable[None]],
    send: Callable[..., Awaitable[str]],
) -> str:
    """Hold a Redis lock while Redis is up. Otherwise keep the advisory lock."""
    if redis_enabled() and await ping_redis():
        try:
            token = await acquire_lock(redis_key, SMTP_LOCK_TTL)
        except Exception:
            logger.warning("Redis lock failed; using Postgres advisory lock")
        else:
            if token is None:
                await session.rollback()
                return "busy"
            stop = asyncio.Event()
            renew = asyncio.create_task(_renew_until(redis_key, token, stop))
            try:
                return await send(session, email, sender)
            finally:
                stop.set()
                await renew
                try:
                    await release_lock(redis_key, token)
                except Exception:
                    logger.warning("Redis lock release failed")
    async with engine.connect() as held:
        acquired = await advisory_try(held, email.workspace_id)
        if not acquired:
            await held.rollback()
            await session.rollback()
            return "busy"
        await held.commit()
        try:
            return await send(session, email, sender)
        finally:
            await _unlock_advisory(held, email.workspace_id, advisory_release)


async def _renew_until(key: str, token: str, stop: asyncio.Event) -> None:
    interval = max(1, SMTP_LOCK_TTL // 3)
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            try:
                await renew_lock(key, token, SMTP_LOCK_TTL)
            except Exception:
                logger.warning("Redis lock renew failed")


async def _unlock_advisory(held, workspace_id: uuid.UUID, release) -> None:
    try:
        await release(held, workspace_id)
        await held.commit()
    except Exception:
        logger.exception(
            "advisory lock release failed workspace_id=%s",
            workspace_id,
        )
        try:
            await held.invalidate()
        except Exception:
            logger.exception(
                "advisory lock connection invalidate failed workspace_id=%s",
                workspace_id,
            )


async def run_once(
    now: datetime | None = None,
    transport: Transport | None = None,
) -> None:
    """One wake. Overdue monitors commit before the later passes. Does not sleep.

    A failure in any pass is logged. The report pass still runs after an
    overdue failure. The reminder pass still runs after a report failure.
    Neither pass can undo a monitor the overdue pass already committed.
    """
    try:
        await run_pass(now)
    except Exception:
        logger.exception("worker pass failed")
    try:
        await run_report_pass(now, transport=transport)
    except Exception:
        logger.exception("workspace report pass failed")
    try:
        await run_reminder_pass(now, transport=transport)
    except Exception:
        logger.exception("down reminder pass failed")


async def main() -> None:
    """Poll until the process is stopped.

    A pass that marks monitors logs the count and those monitor ids. A pass
    that marks nothing is silent. A failed overdue pass is logged. The report
    pass runs after that, then the down-reminder pass. A failure in either
    email pass is logged and does not stop the loop. Redis queues are
    rebuilt from Postgres on startup and every 120 seconds. The loop then
    sleeps and continues.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    await rebuild_queues()
    last_rebuild = time.monotonic()
    while True:
        await run_once()
        now = time.monotonic()
        if now - last_rebuild >= _REBUILD_SECONDS:
            await rebuild_queues()
            last_rebuild = now
        await asyncio.sleep(settings.worker_poll_seconds)


if __name__ == "__main__":
    asyncio.run(main())
