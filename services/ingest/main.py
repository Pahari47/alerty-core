"""Ping ingest process.

Run it as:
uvicorn services.ingest.main:app --port 8001 --no-access-log

The token is in the path, so the access log would store it. The app itself
must not log the token or a ping body.
"""

from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from alertify.config import settings
from alertify.db.models.enums import PingKind
from alertify.db.session import session_factory
from alertify.pings import InvalidRid, PingNotFound, PingRateLimiter, parse_rid, record_ping
from alertify.pings.body import decode_body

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


@app.get("/ping/{token}/start")
@app.post("/ping/{token}/start")
async def ping_start(token: str, request: Request) -> PlainTextResponse:
    return await _record(token, PingKind.START, request)


@app.get("/ping/{token}/fail")
@app.post("/ping/{token}/fail")
async def ping_fail(token: str, request: Request) -> PlainTextResponse:
    return await _record(token, PingKind.FAIL, request)


@app.get("/ping/{token}")
@app.post("/ping/{token}")
async def ping_success(token: str, request: Request) -> PlainTextResponse:
    return await _record(token, PingKind.SUCCESS, request)


async def _record(token: str, kind: PingKind, request: Request) -> PlainTextResponse:
    if not app.state.limiter.allow(token):
        return PlainTextResponse("Too many pings\n", status_code=429)
    try:
        rid = parse_rid(request.query_params.getlist("rid"))
    except InvalidRid:
        return PlainTextResponse("Invalid rid\n", status_code=400)
    body = await _read_body(request)
    async with session_factory() as session:
        try:
            await record_ping(
                session,
                token,
                kind,
                datetime.now(timezone.utc),
                body=body,
                rid=rid,
            )
            await session.commit()
        except PingNotFound:
            await session.rollback()
            return PlainTextResponse("Ping token not found\n", status_code=404)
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
