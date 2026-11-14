"""Missed-ping detector.

Run it from backend-alertify as:

./venv/bin/python -m services.worker.main
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone

from alertify.checks import mark_one_overdue
from alertify.config import settings
from alertify.db.session import session_factory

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


async def main() -> None:
    """Poll until the process is stopped.

    A pass that marks monitors logs the count and those monitor ids. A pass
    that marks nothing is silent. A failed pass is logged, then the loop sleeps
    and continues.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    while True:
        try:
            await run_pass()
        except Exception:
            logger.exception("worker pass failed")
        await asyncio.sleep(settings.worker_poll_seconds)


if __name__ == "__main__":
    asyncio.run(main())
