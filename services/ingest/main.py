"""Ping ingest process.

Run it as:
uvicorn services.ingest.main:app --port 8001 --no-access-log

The token is in the path, so the access log would store it. The app itself
must not log the token or a ping body.
"""

from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from starlette.convertors import Convertor, register_url_convertor

from alertify.config import settings
from alertify.db.models.enums import PingKind
from alertify.db.session import session_factory
from alertify.pings import (
    InvalidExitCode,
    InvalidRid,
    OnlyPost,
    PingNotFound,
    PingRateLimiter,
    parse_exit_code,
    parse_rid,
    record_ping,
)
from alertify.pings.body import decode_body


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

app = FastAPI()
app.state.limiter = PingRateLimiter(
    per_minute=settings.ping_rate_limit_per_minute,
    burst=settings.ping_rate_limit_burst,
)


@app.get("/health")
async def health() -> PlainTextResponse:
    return PlainTextResponse("ok\n")


@app.post("/ping/{token}/log")
async def ping_log(token: str, request: Request) -> PlainTextResponse:
    return await _record(token, PingKind.LOG, request)


# This FastAPI build does not add HEAD to an APIRoute. Starlette's own Route
# would. HEAD is registered here so it hits the same handler and sees method
# HEAD. record_ping then treats it like GET.
@app.head("/ping/{token}/start")
@app.get("/ping/{token}/start")
@app.post("/ping/{token}/start")
async def ping_start(token: str, request: Request) -> PlainTextResponse:
    return await _record(token, PingKind.START, request)


@app.head("/ping/{token}/fail")
@app.get("/ping/{token}/fail")
@app.post("/ping/{token}/fail")
async def ping_fail(token: str, request: Request) -> PlainTextResponse:
    return await _record(token, PingKind.FAIL, request)


@app.head("/ping/{token}/")
@app.get("/ping/{token}/")
@app.post("/ping/{token}/")
async def ping_empty(token: str, request: Request) -> PlainTextResponse:
    """An empty exit-code segment is rejected before rid and the token lookup."""
    if not app.state.limiter.allow(token):
        return PlainTextResponse("Too many pings\n", status_code=429)
    return PlainTextResponse("Invalid exit code\n", status_code=400)


@app.head("/ping/{token}/{code:exit}")
@app.get("/ping/{token}/{code:exit}")
@app.post("/ping/{token}/{code:exit}")
async def ping_exit(token: str, code: str, request: Request) -> PlainTextResponse:
    """Record one exit-code ping. 0 is success. 1 through 255 is fail.

    The rate limit is checked first, then the code, then ``rid``, then the
    token. A bad code does not read the monitor. ``start``, ``fail``, and
    ``log`` are not this route.
    """
    if not app.state.limiter.allow(token):
        return PlainTextResponse("Too many pings\n", status_code=429)
    try:
        exit_code = parse_exit_code(code)
    except InvalidExitCode:
        return PlainTextResponse("Invalid exit code\n", status_code=400)
    kind = PingKind.SUCCESS if exit_code == 0 else PingKind.FAIL
    return await _accept(token, kind, request, exit_code=exit_code)


@app.head("/ping/{token}")
@app.get("/ping/{token}")
@app.post("/ping/{token}")
async def ping_success(token: str, request: Request) -> PlainTextResponse:
    return await _record(token, PingKind.SUCCESS, request)


async def _record(token: str, kind: PingKind, request: Request) -> PlainTextResponse:
    if not app.state.limiter.allow(token):
        return PlainTextResponse("Too many pings\n", status_code=429)
    return await _accept(token, kind, request)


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
    async with session_factory() as session:
        try:
            # HEAD stays HEAD. record_ping rejects it with GET when only_post is set.
            await record_ping(
                session,
                token,
                kind,
                datetime.now(timezone.utc),
                body=body,
                rid=rid,
                exit_code=exit_code,
                method=request.method,
            )
            await session.commit()
        except PingNotFound:
            await session.rollback()
            return PlainTextResponse("Ping token not found\n", status_code=404)
        except OnlyPost:
            await session.rollback()
            return PlainTextResponse("Only POST\n")
        except Exception:
            await session.rollback()
            raise
    return PlainTextResponse("ok\n")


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
