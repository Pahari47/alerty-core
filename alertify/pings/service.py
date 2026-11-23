"""Record a heartbeat ping and list recent pings for a monitor.

Writes flush and do not commit. The caller owns the transaction.
"""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.enums import PingKind
from alertify.db.models.identity import Workspace
from alertify.db.models.monitoring import Monitor, Ping, Project
from alertify.monitors.errors import InvalidMonitor
from alertify.monitors.service import create_slug_monitor, get_monitor
from alertify.monitors.slug import is_legal_slug
from alertify.monitors.status import mark_failed, mark_started, mark_succeeded
from alertify.pings.keywords import classify_filtered_success
from alertify.pings.errors import (
    AmbiguousSlug,
    OnlyPost,
    PingKeyNotFound,
    PingNotFound,
    SlugNotFound,
)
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
    classify: bool = True,
) -> Monitor:
    """Insert one ping for this token and apply the single matching rule.

    The token is the credential. It is not logged and it is not scoped by
    workspace. ``body`` is stored on the ping and is not logged. None stores
    null. ``rid`` is the optional run id, already a UUID or None. A success
    or fail stores ``duration_ms`` when the latest earlier start, success, or
    fail with that same run id is a start. A log stores the run id and never
    a duration. ``exit_code`` is stored only for an exit-code ping: 0 with a
    success, or 1 through 255 with a fail. None stores null, which is what a
    plain success, start, fail, log, or ignored ping uses. The code is not
    copied into events. A log ping inserts the row and leaves status, the
    deadline, ``last_ping_at``, and incidents unchanged. It writes no event.
    An ignored ping does the same: no duration, and it does not close a
    running start.

    When ``keyword_filtering`` is on, a POST whose route kind is success and
    that has no exit code is classified from the stored body. Failure is
    checked first, then success, then start. No match follows
    ``keyword_no_match``. GET and HEAD stay success. Start, fail, log, and
    exit-code pings keep the kind the route already chose. Filtering off
    leaves that POST as success, including when keyword lists are stored.

    ``classify`` defaults to true, which is what ingest uses. False keeps the
    kind this call already chose and still stores the body. A kept success
    still runs the success rule. The body is not logged.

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
    apply_keywords = _require_classify(classify)
    monitor = await _lock_by_token(session, token)
    await _record_locked(
        session,
        monitor,
        ping_kind,
        moment,
        body=body,
        rid=run_id,
        exit_code=code,
        method=http_method,
        classify=apply_keywords,
    )
    return monitor


async def record_slug_ping(
    session: AsyncSession,
    ping_key: str,
    slug: str,
    kind: PingKind,
    now: datetime,
    *,
    body: str | None = None,
    rid: uuid.UUID | None = None,
    exit_code: int | None = None,
    method: str = "POST",
    create: bool = False,
) -> bool:
    """Record one ping for this workspace slug. Return true when a monitor was created.

    The workspace row is locked, then the monitor with this slug. Two or more
    matches raise ``AmbiguousSlug`` and insert nothing, including when
    ``create`` is true. No match raises ``SlugNotFound`` unless ``create`` is
    true, in which case the monitor and the ping are written in this
    transaction. The new monitor is placed in the workspace's earliest
    project. A workspace with no project raises ``InvalidMonitor`` and records
    nothing. The caller commits. An unknown ping key raises
    ``PingKeyNotFound``. The key is not logged. Keyword filtering uses the
    same rule as a token ping: only a POST of this success URL is classified.
    The request that inserts the monitor is recorded in this same transaction,
    including a GET or HEAD, even though the new row stores ``only_post`` true.
    A later read on that monitor does not record.
    """
    moment = _require_aware(now)
    ping_kind = _require_kind(kind)
    run_id = _require_rid(rid)
    code = _require_exit_code(exit_code, ping_kind)
    http_method = _require_method(method)
    if type(create) is not bool:
        raise ValueError("create must be true or false")
    if not is_legal_slug(slug):
        raise ValueError("slug must match ^[a-z0-9_-]+$ and be at most 100 characters")
    workspace = await _lock_workspace_by_ping_key(session, ping_key)
    if workspace is None:
        raise PingKeyNotFound
    matches = list(
        await session.scalars(
            select(Monitor)
            .where(
                Monitor.workspace_id == workspace.id,
                Monitor.slug == slug,
            )
            .with_for_update()
        )
    )
    created = False
    if len(matches) >= 2:
        raise AmbiguousSlug
    if len(matches) == 1:
        monitor = matches[0]
    elif create:
        project = await _earliest_project(session, workspace.id)
        if project is None:
            raise InvalidMonitor("A monitor must belong to a project")
        monitor = await create_slug_monitor(session, project, slug, moment)
        created = True
    else:
        raise SlugNotFound
    await _record_locked(
        session,
        monitor,
        ping_kind,
        moment,
        body=body,
        rid=run_id,
        exit_code=code,
        method=http_method,
        allow_read=created,
    )
    return created


async def record_exit_or_slug(
    session: AsyncSession,
    secret: str,
    segment: str,
    now: datetime,
    *,
    body: str | None = None,
    rid: uuid.UUID | None = None,
    exit_code: int,
    method: str = "POST",
    create: bool = False,
) -> bool:
    """Record a two-segment ping whose second segment is a valid exit code.

    A monitor token wins: the ping stores that exit code. When the first
    segment is not a monitor token and is a workspace ping key, the second
    segment is a slug success ping and the exit code is not stored, even when
    the segment is a number. When it is neither, raise ``PingNotFound``.
    """
    moment = _require_aware(now)
    code = _require_exit_code(exit_code, PingKind.SUCCESS if exit_code == 0 else PingKind.FAIL)
    if code is None:
        raise ValueError("exit_code is required")
    kind = PingKind.SUCCESS if code == 0 else PingKind.FAIL
    http_method = _require_method(method)
    run_id = _require_rid(rid)
    monitor = await session.scalar(
        select(Monitor).where(Monitor.ping_token == secret).with_for_update()
    )
    if monitor is not None:
        await _record_locked(
            session,
            monitor,
            kind,
            moment,
            body=body,
            rid=run_id,
            exit_code=code,
            method=http_method,
        )
        return False
    try:
        return await record_slug_ping(
            session,
            secret,
            segment,
            PingKind.SUCCESS,
            moment,
            body=body,
            rid=run_id,
            exit_code=None,
            method=http_method,
            create=create,
        )
    except PingKeyNotFound:
        raise PingNotFound from None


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
        raise ValueError("Ping kind must be success, start, fail, log, or ignored.") from exc


def _require_method(method: str) -> str:
    """Normalize an HTTP method. The token is not part of this check."""
    if not isinstance(method, str) or method.strip() == "":
        raise ValueError("method must be an HTTP method")
    return method.strip().upper()


def _require_classify(classify: bool) -> bool:
    """True classifies a filtered success. False keeps the kind already chosen."""
    if type(classify) is not bool:
        raise ValueError("classify must be true or false")
    return classify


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
    with the same run id. Null matches null. A log or an ignored ping is left
    out, so it cannot sit between a start and its completion. A success or
    fail in that spot means this completion has no pair.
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


async def _record_locked(
    session: AsyncSession,
    monitor: Monitor,
    kind: PingKind,
    moment: datetime,
    *,
    body: str | None,
    rid: uuid.UUID | None,
    exit_code: int | None,
    method: str,
    classify: bool = True,
    allow_read: bool = False,
) -> None:
    """Insert the ping and apply its rule. ``monitor`` is already the target row.

    ``allow_read`` is true only for the request that just inserted this
    monitor. That request records. A later GET or HEAD still raises
    ``OnlyPost`` when the flag is set.
    """
    if monitor.only_post and method != "POST" and not allow_read:
        raise OnlyPost
    stored_body = _clean_body(body)
    recorded = _filtered_kind(
        monitor,
        kind,
        method,
        exit_code,
        stored_body,
        classify=classify,
    )
    duration_ms = None
    if recorded in _COMPLETIONS:
        duration_ms = await _paired_duration(session, monitor, rid, moment)
    session.add(
        Ping(
            workspace_id=monitor.workspace_id,
            monitor_id=monitor.id,
            kind=recorded.value,
            received_at=moment,
            body=stored_body,
            rid=rid,
            duration_ms=duration_ms,
            exit_code=exit_code,
        )
    )
    # The down or recovery event reads this ping. Flush it first.
    await session.flush()
    if recorded in (PingKind.LOG, PingKind.IGNORED):
        return
    if recorded == PingKind.SUCCESS:
        await mark_succeeded(session, monitor, moment)
    elif recorded == PingKind.START:
        await mark_started(session, monitor, moment)
    elif recorded == PingKind.FAIL:
        await mark_failed(session, monitor, moment)
    else:
        raise ValueError("Ping kind must be success, start, fail, log, or ignored.")


def _filtered_kind(
    monitor: Monitor,
    kind: PingKind,
    method: str,
    exit_code: int | None,
    stored_body: str | None,
    *,
    classify: bool = True,
) -> PingKind:
    """Keep the route kind unless this POST of the success URL is filtered.

    Filtering applies only when it is on, the method is POST, the route kind
    is success, and there is no exit code. GET and HEAD stay success. Start,
    fail, log, and an exit-code ping keep the kind the route already chose.
    ``classify`` false keeps that kind and does not read the keyword lists.
    """
    if not classify:
        return kind
    if (
        kind == PingKind.SUCCESS
        and exit_code is None
        and method == "POST"
        and monitor.keyword_filtering
    ):
        return classify_filtered_success(
            failure_keywords=monitor.failure_keywords,
            success_keywords=monitor.success_keywords,
            start_keywords=monitor.start_keywords,
            keyword_no_match=monitor.keyword_no_match,
            stored_body=stored_body,
        )
    return kind


async def _lock_workspace_by_ping_key(session: AsyncSession, ping_key: str) -> Workspace | None:
    return await session.scalar(
        select(Workspace).where(Workspace.ping_key == ping_key).with_for_update()
    )


async def _earliest_project(session: AsyncSession, workspace_id: uuid.UUID) -> Project | None:
    """The project create=1 uses: oldest created_at, then id."""
    return await session.scalar(
        select(Project)
        .where(Project.workspace_id == workspace_id)
        .order_by(Project.created_at.asc(), Project.id.asc())
        .limit(1)
    )


async def _lock_by_token(session: AsyncSession, token: str) -> Monitor:
    statement = select(Monitor).where(Monitor.ping_token == token).with_for_update()
    monitor = await session.scalar(statement)
    if monitor is None:
        raise PingNotFound
    return monitor
