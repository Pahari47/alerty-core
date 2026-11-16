"""Record a heartbeat ping and list recent pings for a monitor.

Writes flush and do not commit. The caller owns the transaction.
"""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.enums import PingKind
from alertify.db.models.monitoring import Monitor, Ping
from alertify.monitors.service import get_monitor
from alertify.monitors.status import mark_failed, mark_started, mark_succeeded
from alertify.pings.errors import OnlyPost, PingNotFound
from alertify.plans import PingHistory, enforce_plan

_LATEST = 50
_COMPLETIONS = (PingKind.SUCCESS, PingKind.FAIL)
_PAIR_KINDS = (
    PingKind.START.value,
    PingKind.SUCCESS.value,
    PingKind.FAIL.value,
)


async def record_ping(
    session: AsyncSession,
    token: str,
    kind: PingKind,
    now: datetime,
    *,
    body: str | None = None,
    rid: uuid.UUID | None = None,
    exit_code: int | None = None,
    method: str = "POST",
) -> Monitor:
    """Insert one ping for this token and apply the single matching rule.

    The token is the credential. It is not logged and it is not scoped by
    workspace. ``body`` is stored on the ping and is not logged. None stores
    null. ``rid`` is the optional run id, already a UUID or None. A success
    or fail stores ``duration_ms`` when the latest earlier start, success, or
    fail with that same run id is a start. A log stores the run id and never
    a duration. ``exit_code`` is stored only for an exit-code ping: 0 with a
    success, or 1 through 255 with a fail. None stores null, which is what a
    plain success, start, fail, or log uses. The code is not copied into
    events. A log ping inserts the row and leaves status, the deadline,
    ``last_ping_at``, and incidents unchanged. It writes no event.

    ``method`` is the HTTP method. Callers that are not HTTP pass the default
    POST, which records. The token is resolved before ``only_post`` is read.
    When that flag is true, anything other than POST raises ``OnlyPost`` and
    inserts nothing. Starlette 1.10 leaves HEAD as HEAD, so HEAD is not POST.
    """
    moment = _require_aware(now)
    ping_kind = _require_kind(kind)
    run_id = _require_rid(rid)
    code = _require_exit_code(exit_code, ping_kind)
    http_method = _require_method(method)
    monitor = await _lock_by_token(session, token)
    if monitor.only_post and http_method != "POST":
        raise OnlyPost
    duration_ms = None
    if ping_kind in _COMPLETIONS:
        duration_ms = await _paired_duration(session, monitor, run_id, moment)
    session.add(
        Ping(
            workspace_id=monitor.workspace_id,
            monitor_id=monitor.id,
            kind=ping_kind.value,
            received_at=moment,
            body=_clean_body(body),
            rid=run_id,
            duration_ms=duration_ms,
            exit_code=code,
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


def _require_method(method: str) -> str:
    """Normalize an HTTP method. The token is not part of this check."""
    if not isinstance(method, str) or method.strip() == "":
        raise ValueError("method must be an HTTP method")
    return method.strip().upper()


def _require_rid(rid: uuid.UUID | None) -> uuid.UUID | None:
    if rid is None:
        return None
    if not isinstance(rid, uuid.UUID):
        raise ValueError("rid must be a UUID or None")
    return rid


def _require_exit_code(exit_code: int | None, kind: PingKind) -> int | None:
    """None stores null. 0 is a success. 1 through 255 is a fail."""
    if exit_code is None:
        return None
    if type(exit_code) is not int or exit_code < 0 or exit_code > 255:
        raise ValueError("exit_code must be an integer from 0 through 255, or None")
    if exit_code == 0 and kind != PingKind.SUCCESS:
        raise ValueError("exit_code 0 is a success ping")
    if exit_code > 0 and kind != PingKind.FAIL:
        raise ValueError("exit_code 1 through 255 is a fail ping")
    return exit_code


def _clean_body(body: str | None) -> str | None:
    """Store null for an empty body. Postgres text cannot hold a NUL byte."""
    if body is None:
        return None
    cleaned = body.replace("\x00", "")
    if cleaned == "":
        return None
    return cleaned


async def _paired_duration(
    session: AsyncSession,
    monitor: Monitor,
    rid: uuid.UUID | None,
    moment: datetime,
) -> int | None:
    """Whole milliseconds from the paired start, or null when there is none.

    One indexed read while ``monitor`` is already locked. The row is the
    latest earlier start, success, or fail for this monitor and workspace
    with the same run id. Null matches null. A log is ignored, so it cannot
    sit between a start and its completion. A success or fail in that spot
    means this completion has no pair.
    """
    same_rid = Ping.rid.is_(None) if rid is None else Ping.rid == rid
    previous = await session.scalar(
        select(Ping)
        .where(
            Ping.workspace_id == monitor.workspace_id,
            Ping.monitor_id == monitor.id,
            same_rid,
            Ping.kind.in_(_PAIR_KINDS),
            Ping.received_at < moment,
        )
        .order_by(Ping.received_at.desc())
        .limit(1)
    )
    if previous is None or previous.kind != PingKind.START.value:
        return None
    return _whole_milliseconds(moment - previous.received_at)


def _whole_milliseconds(delta: timedelta) -> int:
    """Whole milliseconds in ``delta``. A fraction of a millisecond is dropped."""
    return delta // timedelta(milliseconds=1)


async def _lock_by_token(session: AsyncSession, token: str) -> Monitor:
    statement = select(Monitor).where(Monitor.ping_token == token).with_for_update()
    monitor = await session.scalar(statement)
    if monitor is None:
        raise PingNotFound
    return monitor
