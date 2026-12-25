"""Ping ingest process.

Run it as:
uvicorn services.ingest.main:app --port 8001 --no-access-log

The token is in the path, so the access log would store it. The app itself
must not log the token or a ping body.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi.responses import PlainTextResponse
from starlette.convertors import Convertor, register_url_convertor

from alertify.config import settings
from alertify.db.session import session_factory
from alertify.delivery_queue import publish_unprocessed_alerts
from alertify.due import sync_due
from alertify.http import client_ip, docs_kwargs
from alertify.db.models.enums import PingKind
from alertify.db.models.identity import Workspace
from alertify.db.models.monitoring import Monitor
from alertify.monitors.errors import InvalidMonitor, SlugConflict
from alertify.monitors.slug import is_legal_slug
from alertify.pings import (
    AmbiguousSlug,
    InvalidExitCode,
    InvalidRid,
    OnlyPost,
    PingKeyNotFound,
    PingNotFound,
    PingRateLimiter,
    SlugNotFound,
    parse_exit_code,
    parse_rid,
    record_exit_or_slug,
    record_ping,
    record_slug_ping,
)
from alertify.pings.body import decode_body
from alertify.pings.redis_limit import RedisRateLimiter, hash_limit_secret
from alertify.plans import PlanLimit
from alertify.redis import redis_enabled

@dataclass(frozen=True)
class _DueSnapshot:
    """Committed monitor fields needed to update the due set. No secrets."""

    created: bool
    monitor_id: uuid.UUID
    next_expected_at: datetime | None
    status: str


_PingWrite = Callable[[AsyncSession], Awaitable[_DueSnapshot]]


class _ExitSegment(Convertor[str]):
    """One path segment that is not the start, fail, or log route.

    Those words keep their own routes, including GET /log, which stays
    method-not-allowed instead of becoming an exit-code ping.
    """

    regex = r"(?!(?:start|fail|log)$)[^/]+"

    def convert(self, value: str) -> str:
        return value

    def to_string(self, value: str) -> str:
        text = str(value)
        if not text or "/" in text:
            raise ValueError("exit segment must be one non-empty path segment")
        return text


register_url_convertor("exit", _ExitSegment())

app = FastAPI(**docs_kwargs(settings.environment))
app.state.limiter = PingRateLimiter(
    per_minute=settings.ping_rate_limit_per_minute,
    burst=settings.ping_rate_limit_burst,
)
app.state.process_limiter = PingRateLimiter(per_minute=2000, burst=100)
app.state.ip_limiter = PingRateLimiter(per_minute=300, burst=40)

_redis_process_limiter = RedisRateLimiter(
    redis_key="ingest:rl:process",
    per_minute=2000,
    burst=100,
)
_redis_ip_limiter = RedisRateLimiter(prefix="ingest:rl:ip:", per_minute=300, burst=40)
_redis_secret_limiter = RedisRateLimiter(
    prefix="ingest:rl:secret:",
    per_minute=settings.ping_rate_limit_per_minute,
    burst=settings.ping_rate_limit_burst,
)


@app.get("/health")
async def health() -> PlainTextResponse:
    return PlainTextResponse("ok\n")


@app.get("/robots.txt")
async def robots() -> PlainTextResponse:
    """Crawlers must not follow ping URLs. This path is not a token."""
    return PlainTextResponse("User-agent: *\nDisallow: /\n")


@app.post("/ping/{token}/log")
async def ping_log(token: str, request: Request) -> PlainTextResponse:
    return await _record(token, PingKind.LOG, request)


@app.post("/ping/{key}/{slug}/log")
async def slug_log(key: str, slug: str, request: Request) -> PlainTextResponse:
    return await _slug_entry(key, slug, PingKind.LOG, request)


# This FastAPI build does not add HEAD to an APIRoute. Starlette's own Route
# would. HEAD is registered here so it hits the same handler and sees method
# HEAD. record_ping then treats it like GET.
@app.head("/ping/{token}/start")
@app.get("/ping/{token}/start")
@app.post("/ping/{token}/start")
async def ping_start(token: str, request: Request) -> PlainTextResponse:
    return await _record(token, PingKind.START, request)


@app.head("/ping/{key}/{slug}/start")
@app.get("/ping/{key}/{slug}/start")
@app.post("/ping/{key}/{slug}/start")
async def slug_start(key: str, slug: str, request: Request) -> PlainTextResponse:
    return await _slug_entry(key, slug, PingKind.START, request)


@app.head("/ping/{token}/fail")
@app.get("/ping/{token}/fail")
@app.post("/ping/{token}/fail")
async def ping_fail(token: str, request: Request) -> PlainTextResponse:
    return await _record(token, PingKind.FAIL, request)


@app.head("/ping/{key}/{slug}/fail")
@app.get("/ping/{key}/{slug}/fail")
@app.post("/ping/{key}/{slug}/fail")
async def slug_fail(key: str, slug: str, request: Request) -> PlainTextResponse:
    return await _slug_entry(key, slug, PingKind.FAIL, request)


@app.head("/ping/{token}/")
@app.get("/ping/{token}/")
@app.post("/ping/{token}/")
async def ping_empty(token: str, request: Request) -> PlainTextResponse:
    """An empty exit-code segment is rejected before rid and the token lookup."""
    limited = await _limit_ping(request, token)
    if limited is not None:
        return limited
    return PlainTextResponse("Invalid exit code\n", status_code=400)


@app.head("/ping/{key}/{slug}/")
@app.get("/ping/{key}/{slug}/")
@app.post("/ping/{key}/{slug}/")
async def slug_empty(key: str, slug: str, request: Request) -> PlainTextResponse:
    """An empty exit-code segment on a slug URL is rejected before lookup."""
    limited = await _limit_ping(request, key)
    if limited is not None:
        return limited
    return PlainTextResponse("Invalid exit code\n", status_code=400)


@app.head("/ping/{key}/{slug}/{code:exit}")
@app.get("/ping/{key}/{slug}/{code:exit}")
@app.post("/ping/{key}/{slug}/{code:exit}")
async def slug_exit(key: str, slug: str, code: str, request: Request) -> PlainTextResponse:
    """Record an exit-code ping for a slug. Rate limit, then the slug, then the code."""
    limited = await _limit_ping(request, key)
    if limited is not None:
        return limited
    if not is_legal_slug(slug):
        return PlainTextResponse("Invalid exit code\n", status_code=400)
    try:
        exit_code = parse_exit_code(code)
    except InvalidExitCode:
        return PlainTextResponse("Invalid exit code\n", status_code=400)
    kind = PingKind.SUCCESS if exit_code == 0 else PingKind.FAIL
    return await _slug_allowed(key, slug, kind, request, exit_code=exit_code)


@app.head("/ping/{token}/{code:exit}")
@app.get("/ping/{token}/{code:exit}")
@app.post("/ping/{token}/{code:exit}")
async def ping_exit(token: str, code: str, request: Request) -> PlainTextResponse:
    """Record one exit-code ping, or a slug success when the segment is a slug.

    The rate limit is checked first. A segment that is not an exit code and
    not a legal slug is 400 and does not read a row. A valid exit code checks
    ``rid``, then the monitor token. A token hit stores the exit code. A miss
    that is a ping key is a slug success ping, even when the segment is a
    number. ``start``, ``fail``, and ``log`` are not this route.
    """
    limited = await _limit_ping(request, token)
    if limited is not None:
        return limited
    try:
        exit_code = parse_exit_code(code)
    except InvalidExitCode:
        # A legal slug is a project success URL. Anything else is still a bad
        # exit code and does not read a row, even when rid is also bad.
        if not is_legal_slug(code):
            return PlainTextResponse("Invalid exit code\n", status_code=400)
        return await _slug_allowed(token, code, PingKind.SUCCESS, request)
    return await _exit_or_slug(token, code, exit_code, request)


@app.head("/ping/{token}")
@app.get("/ping/{token}")
@app.post("/ping/{token}")
async def ping_success(token: str, request: Request) -> PlainTextResponse:
    return await _record(token, PingKind.SUCCESS, request)


async def _slug_entry(
    key: str,
    slug: str,
    kind: PingKind,
    request: Request,
) -> PlainTextResponse:
    """Rate-limit, reject an illegal slug, then record. The key is the limit bucket."""
    limited = await _limit_ping(request, key)
    if limited is not None:
        return limited
    if not is_legal_slug(slug):
        return PlainTextResponse("Invalid exit code\n", status_code=400)
    return await _slug_allowed(key, slug, kind, request)


async def _slug_allowed(
    key: str,
    slug: str,
    kind: PingKind,
    request: Request,
    *,
    exit_code: int | None = None,
) -> PlainTextResponse:
    """``rid`` is checked before the ping key is read. ``create=1`` is one value."""
    try:
        rid = parse_rid(request.query_params.getlist("rid"))
    except InvalidRid:
        return PlainTextResponse("Invalid rid\n", status_code=400)
    body = await _read_body(request)

    async def _record_slug(session: AsyncSession) -> _DueSnapshot:
        created = await record_slug_ping(
            session,
            key,
            slug,
            kind,
            datetime.now(timezone.utc),
            body=body,
            rid=rid,
            exit_code=exit_code,
            method=request.method,
            create=_wants_create(request),
        )
        monitor = await _slug_monitor(session, key, slug)
        return _snapshot(monitor, created=created)

    return await _in_session(_record_slug)


async def _exit_or_slug(
    secret: str,
    segment: str,
    exit_code: int,
    request: Request,
) -> PlainTextResponse:
    """A monitor token is an exit-code ping. A ping key is a slug success ping."""
    try:
        rid = parse_rid(request.query_params.getlist("rid"))
    except InvalidRid:
        return PlainTextResponse("Invalid rid\n", status_code=400)
    body = await _read_body(request)

    async def _record_exit(session: AsyncSession) -> _DueSnapshot:
        created = await record_exit_or_slug(
            session,
            secret,
            segment,
            datetime.now(timezone.utc),
            body=body,
            rid=rid,
            exit_code=exit_code,
            method=request.method,
            create=_wants_create(request),
        )
        monitor = await session.scalar(select(Monitor).where(Monitor.ping_token == secret))
        if monitor is None:
            monitor = await _slug_monitor(session, secret, segment)
        return _snapshot(monitor, created=created)

    return await _in_session(_record_exit)


def _wants_create(request: Request) -> bool:
    """True only when the query has a single ``create=1``. Any other value does not create."""
    return request.query_params.getlist("create") == ["1"]


async def _record(token: str, kind: PingKind, request: Request) -> PlainTextResponse:
    limited = await _limit_ping(request, token)
    if limited is not None:
        return limited
    return await _accept(token, kind, request)


async def _limit_ping(request: Request, secret: str) -> PlainTextResponse | None:
    """Process, then client IP, then the ping secret. Health does not call this.

    A denial is plain text and does not open a database session. The secret
    bucket is still spent when a later check rejects ``rid`` or the exit code.
    Redis, when enabled, is shared across ingest processes. A Redis error
    allows the ping.
    """
    if redis_enabled():
        return await _limit_ping_redis(request, secret)
    process = app.state.process_limiter
    if not process.allow("ingest"):
        return _too_many(process.retry_after("ingest"))
    addresses = app.state.ip_limiter
    ip = client_ip(request)
    if not addresses.allow(ip):
        return _too_many(addresses.retry_after(ip))
    secrets = app.state.limiter
    if not secrets.allow(secret):
        return _too_many(secrets.retry_after(secret))
    return None


async def _limit_ping_redis(request: Request, secret: str) -> PlainTextResponse | None:
    if not await _redis_process_limiter.allow(""):
        return _too_many(await _redis_process_limiter.retry_after(""))
    ip = client_ip(request)
    if not await _redis_ip_limiter.allow(ip):
        return _too_many(await _redis_ip_limiter.retry_after(ip))
    hashed = hash_limit_secret(secret)
    if not await _redis_secret_limiter.allow(hashed):
        return _too_many(await _redis_secret_limiter.retry_after(hashed))
    return None


def _too_many(retry_after: int) -> PlainTextResponse:
    return PlainTextResponse(
        "Too many pings\n",
        status_code=429,
        headers={"Retry-After": str(retry_after)},
    )


async def _accept(
    token: str,
    kind: PingKind,
    request: Request,
    *,
    exit_code: int | None = None,
) -> PlainTextResponse:
    try:
        rid = parse_rid(request.query_params.getlist("rid"))
    except InvalidRid:
        return PlainTextResponse("Invalid rid\n", status_code=400)
    body = await _read_body(request)

    async def _record_token(session: AsyncSession) -> _DueSnapshot:
        # HEAD stays HEAD. record_ping rejects it when only_post is set.
        monitor = await record_ping(
            session,
            token,
            kind,
            datetime.now(timezone.utc),
            body=body,
            rid=rid,
            exit_code=exit_code,
            method=request.method,
        )
        return _snapshot(monitor, created=False)

    return await _in_session(_record_token)


async def _in_session(work: _PingWrite) -> PlainTextResponse:
    """Commit one ping write, then sync the due set. Map domain errors to plain text."""
    async with session_factory() as session:
        try:
            snapshot = await work(session)
            await session.commit()
        except Exception as exc:
            await session.rollback()
            response = _plain_error(exc)
            if response is None:
                raise
            return response
    await sync_due(snapshot.monitor_id, snapshot.next_expected_at, snapshot.status)
    await _publish_alerts(snapshot.monitor_id)
    return PlainTextResponse("ok\n", status_code=201 if snapshot.created else 200)


async def _publish_alerts(monitor_id: uuid.UUID) -> None:
    """LPUSH unprocessed alert events after the ping commit. Redis errors do not fail the ping."""
    if not redis_enabled():
        return
    try:
        async with session_factory() as session:
            await publish_unprocessed_alerts(session, monitor_id)
    except Exception:
        return


def _snapshot(monitor: Monitor, *, created: bool) -> _DueSnapshot:
    return _DueSnapshot(
        created=created,
        monitor_id=monitor.id,
        next_expected_at=monitor.next_expected_at,
        status=monitor.status,
    )


async def _slug_monitor(session: AsyncSession, ping_key: str, slug: str) -> Monitor:
    """The monitor just written for this slug. The ping key is not logged."""
    workspace_id = await session.scalar(select(Workspace.id).where(Workspace.ping_key == ping_key))
    if workspace_id is None:
        raise RuntimeError("slug ping committed without a workspace")
    monitor = await session.scalar(
        select(Monitor).where(
            Monitor.workspace_id == workspace_id,
            Monitor.slug == slug,
        )
    )
    if monitor is None:
        raise RuntimeError("slug ping committed without a monitor")
    return monitor


def _plain_error(exc: Exception) -> PlainTextResponse | None:
    if isinstance(exc, PingNotFound):
        return PlainTextResponse("Ping token not found\n", status_code=404)
    if isinstance(exc, PingKeyNotFound):
        return PlainTextResponse("Ping key not found\n", status_code=404)
    if isinstance(exc, SlugNotFound):
        return PlainTextResponse("Slug not found\n", status_code=404)
    if isinstance(exc, AmbiguousSlug):
        return PlainTextResponse("Ambiguous slug\n", status_code=409)
    if isinstance(exc, SlugConflict):
        return PlainTextResponse(f"{exc}\n", status_code=409)
    if isinstance(exc, InvalidMonitor):
        return PlainTextResponse(f"{exc}\n", status_code=400)
    if isinstance(exc, OnlyPost):
        return PlainTextResponse("Only POST\n")
    if isinstance(exc, PlanLimit):
        return PlainTextResponse(f"{exc}\n", status_code=400)
    return None


async def _read_body(request: Request) -> str | None:
    """Keep the first capped bytes of a POST body. A GET stores nothing.

    Reading stops at the cap so the rest of a large upload is not kept.
    """
    if request.method != "POST":
        return None
    limit = settings.ping_body_limit_bytes
    kept = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        room = limit - len(kept)
        if room <= 0:
            break
        if len(chunk) > room:
            kept.extend(chunk[:room])
            break
        kept.extend(chunk)
    return decode_body(bytes(kept))


# Root aliases for ping.alerty.in. /ping/... stays registered above so a
# legacy path is not read as a slug whose key is the word "ping". /health
# and /robots.txt are registered first and are not pings.
@app.post("/{token}/log")
async def root_log(token: str, request: Request) -> PlainTextResponse:
    return await ping_log(token, request)


@app.post("/{key}/{slug}/log")
async def root_slug_log(key: str, slug: str, request: Request) -> PlainTextResponse:
    return await slug_log(key, slug, request)


@app.head("/{token}/start")
@app.get("/{token}/start")
@app.post("/{token}/start")
async def root_start(token: str, request: Request) -> PlainTextResponse:
    return await ping_start(token, request)


@app.head("/{key}/{slug}/start")
@app.get("/{key}/{slug}/start")
@app.post("/{key}/{slug}/start")
async def root_slug_start(key: str, slug: str, request: Request) -> PlainTextResponse:
    return await slug_start(key, slug, request)


@app.head("/{token}/fail")
@app.get("/{token}/fail")
@app.post("/{token}/fail")
async def root_fail(token: str, request: Request) -> PlainTextResponse:
    return await ping_fail(token, request)


@app.head("/{key}/{slug}/fail")
@app.get("/{key}/{slug}/fail")
@app.post("/{key}/{slug}/fail")
async def root_slug_fail(key: str, slug: str, request: Request) -> PlainTextResponse:
    return await slug_fail(key, slug, request)


@app.head("/{token}/")
@app.get("/{token}/")
@app.post("/{token}/")
async def root_empty(token: str, request: Request) -> PlainTextResponse:
    return await ping_empty(token, request)


@app.head("/{key}/{slug}/")
@app.get("/{key}/{slug}/")
@app.post("/{key}/{slug}/")
async def root_slug_empty(key: str, slug: str, request: Request) -> PlainTextResponse:
    return await slug_empty(key, slug, request)


@app.head("/{key}/{slug}/{code:exit}")
@app.get("/{key}/{slug}/{code:exit}")
@app.post("/{key}/{slug}/{code:exit}")
async def root_slug_exit(key: str, slug: str, code: str, request: Request) -> PlainTextResponse:
    return await slug_exit(key, slug, code, request)


@app.head("/{token}/{code:exit}")
@app.get("/{token}/{code:exit}")
@app.post("/{token}/{code:exit}")
async def root_exit(token: str, code: str, request: Request) -> PlainTextResponse:
    return await ping_exit(token, code, request)


@app.head("/{token}")
@app.get("/{token}")
@app.post("/{token}")
async def root_success(token: str, request: Request) -> PlainTextResponse:
    return await ping_success(token, request)
