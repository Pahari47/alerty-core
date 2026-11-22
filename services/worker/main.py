"""Missed-ping detector, workspace report sender, and down-reminder sender.

Run it from backend-alertify as:

./venv/bin/python -m services.worker.main
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone

from alertify.checks import mark_one_overdue
from alertify.config import settings
from alertify.db.session import engine, session_factory
from alertify.notifications.transport import Transport, default_transport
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


async def run_pass(now: datetime | None = None) -> int:
    """Mark every monitor that is overdue at ``now``.

    Uses the current UTC time when ``now`` is omitted. One monitor is claimed,
    marked, and committed per transaction. Returns how many were marked.
    A failure rolls that session back and propagates. Does not sleep.
    """
    moment = datetime.now(timezone.utc) if now is None else now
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
        marked_ids.append(monitor_id)
    if marked_ids:
        logger.info(
            "marked %s monitors down: %s",
            len(marked_ids),
            [str(monitor_id) for monitor_id in marked_ids],
        )
    return len(marked_ids)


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
            outcome = await _send_claimed(session, email, sender)
            if outcome == "sent":
                return 1
            if outcome == "unconfigured":
                return 0


async def _send_claimed(session, email, sender: Transport) -> str:
    """Release the row lock, send, then record. Returns sent, failed, or unconfigured.

    The advisory lock is held on its own connection for the SMTP call. That
    connection is not the session's connection, so committing the row lock
    does not drop it.
    """
    async with engine.connect() as held:
        acquired = await try_report_lock(held, email.workspace_id)
        if not acquired:
            await held.rollback()
            await session.rollback()
            return "busy"
        await held.commit()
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
        else:
            logger.info(
                "sent workspace report workspace_id=%s period=%s",
                email.workspace_id,
                email.period_key,
            )
            return "sent"
        finally:
            await _unlock_held(held, email.workspace_id)


async def _unlock_held(held, workspace_id: uuid.UUID) -> None:
    try:
        await release_report_lock(held, workspace_id)
        await held.commit()
    except Exception:
        logger.exception(
            "workspace report lock release failed workspace_id=%s",
            workspace_id,
        )
        try:
            await held.invalidate()
        except Exception:
            logger.exception(
                "workspace report connection invalidate failed workspace_id=%s",
                workspace_id,
            )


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
            outcome = await _send_reminder(session, email, sender)
            if outcome == "sent":
                return 1
            if outcome == "unconfigured":
                return 0


async def _send_reminder(session, email, sender: Transport) -> str:
    """Release the row lock, send, then record. Returns sent, failed, or unconfigured.

    The advisory lock is held on its own connection for the SMTP call. That
    connection is not the session's connection, so committing the row lock
    does not drop it.
    """
    async with engine.connect() as held:
        acquired = await try_reminder_lock(held, email.workspace_id)
        if not acquired:
            await held.rollback()
            await session.rollback()
            return "busy"
        await held.commit()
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
        else:
            logger.info(
                "sent down reminder workspace_id=%s",
                email.workspace_id,
            )
            return "sent"
        finally:
            await _unlock_reminder(held, email.workspace_id)


async def _unlock_reminder(held, workspace_id: uuid.UUID) -> None:
    try:
        await release_reminder_lock(held, workspace_id)
        await held.commit()
    except Exception:
        logger.exception(
            "down reminder lock release failed workspace_id=%s",
            workspace_id,
        )
        try:
            await held.invalidate()
        except Exception:
            logger.exception(
                "down reminder connection invalidate failed workspace_id=%s",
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
    email pass is logged and does not stop the loop. The loop then sleeps
    and continues.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    while True:
        await run_once()
        await asyncio.sleep(settings.worker_poll_seconds)


if __name__ == "__main__":
    asyncio.run(main())
