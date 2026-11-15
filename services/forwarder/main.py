"""Deliver unprocessed monitor alerts.

Run it from backend-alertify as:

./venv/bin/python -m services.forwarder.main
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone

from alertify.config import settings
from alertify.db.session import session_factory
from alertify.notifications import default_sender, deliver_one, enqueue_one
from alertify.notifications.queue import Sender

logger = logging.getLogger(__name__)


async def run_pass(now: datetime | None = None, sender: Sender | None = None) -> int:
    """Enqueue every waiting alert, then deliver every due notification.

    Uses the current UTC time when ``now`` is omitted. The real channel
    sender is used when ``sender`` is omitted. One event is enqueued and
    committed per transaction, then one notification is sent and committed
    per transaction. Returns how many deliveries finished, including those
    left pending for a later try. A failure rolls that session back and
    propagates. Does not sleep.
    """
    moment = datetime.now(timezone.utc) if now is None else now
    chosen = default_sender if sender is None else sender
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
                notification = await deliver_one(session, moment, sender=chosen)
                if notification is None:
                    await session.rollback()
                    break
                notification_id = notification.id
                await session.commit()
            except Exception:
                await session.rollback()
                raise
        finished_ids.append(notification_id)
    if finished_ids:
        logger.info(
            "finished %s notification deliveries: %s",
            len(finished_ids),
            [str(notification_id) for notification_id in finished_ids],
        )
    return len(finished_ids)


async def main() -> None:
    """Poll until the process is stopped.

    A pass that delivers logs the count and those notification ids. A pass
    that delivers nothing is silent. A failed pass is logged, then the loop
    sleeps and continues.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    while True:
        try:
            await run_pass()
        except Exception:
            logger.exception("forwarder pass failed")
        await asyncio.sleep(settings.forwarder_poll_seconds)


if __name__ == "__main__":
    asyncio.run(main())
