"""Record a heartbeat ping and list recent pings for a monitor.

Writes flush and do not commit. The caller owns the transaction.
"""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.enums import PingKind
from alertify.db.models.monitoring import Monitor, Ping
from alertify.monitors.service import get_monitor
from alertify.monitors.status import mark_failed, mark_started, mark_succeeded
from alertify.pings.errors import PingNotFound
from alertify.plans import PingHistory, enforce_plan

_LATEST = 50


async def record_ping(
    session: AsyncSession,
    token: str,
    kind: PingKind,
    now: datetime,
    *,
    body: str | None = None,
) -> Monitor:
    """Insert one ping for this token and apply the single matching rule.

    The token is the credential. It is not logged and it is not scoped by
    workspace. ``body`` is stored on the ping and is not logged. None stores
    null. A log ping inserts the row and leaves status, the deadline,
    ``last_ping_at``, and incidents unchanged. It writes no event.
    """
    moment = _require_aware(now)
    ping_kind = _require_kind(kind)
    monitor = await _lock_by_token(session, token)
    session.add(
        Ping(
            workspace_id=monitor.workspace_id,
            monitor_id=monitor.id,
            kind=ping_kind.value,
            received_at=moment,
            body=_clean_body(body),
        )
    )
    # The down or recovery event reads this ping. Flush it first.
    await session.flush()
    if ping_kind == PingKind.LOG:
        return monitor
    if ping_kind == PingKind.SUCCESS:
        await mark_succeeded(session, monitor, moment)
    elif ping_kind == PingKind.START:
        await mark_started(session, monitor, moment)
    elif ping_kind == PingKind.FAIL:
        await mark_failed(session, monitor, moment)
    else:
        raise ValueError("Ping kind must be success, start, fail, or log.")
    return monitor


async def list_pings(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    now: datetime,
) -> list[Ping]:
    """Return the latest 50 pings inside the plan window, newest first.

    ``received_at`` older than the cutoff is omitted. The row stays in the
    table. A monitor outside the workspace raises the same error as a missing id.
    """
    moment = _require_aware(now)
    await get_monitor(session, workspace_id, monitor_id)
    cutoff = await enforce_plan(session, workspace_id, PingHistory(moment))
    if not isinstance(cutoff, datetime):
        raise RuntimeError("Ping history did not return a cutoff.")
    statement = (
        select(Ping)
        .where(
            Ping.workspace_id == workspace_id,
            Ping.monitor_id == monitor_id,
            Ping.received_at >= cutoff,
        )
        .order_by(Ping.received_at.desc(), Ping.id.desc())
        .limit(_LATEST)
    )
    return list(await session.scalars(statement))


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware UTC")
    return now


def _require_kind(kind: PingKind) -> PingKind:
    try:
        return PingKind(kind)
    except ValueError as exc:
        raise ValueError("Ping kind must be success, start, fail, or log.") from exc


def _clean_body(body: str | None) -> str | None:
    """Store null for an empty body. Postgres text cannot hold a NUL byte."""
    if body is None:
        return None
    cleaned = body.replace("\x00", "")
    if cleaned == "":
        return None
    return cleaned


async def _lock_by_token(session: AsyncSession, token: str) -> Monitor:
    statement = select(Monitor).where(Monitor.ping_token == token).with_for_update()
    monitor = await session.scalar(statement)
    if monitor is None:
        raise PingNotFound
    return monitor
