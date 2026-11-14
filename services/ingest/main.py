"""Ping ingest process.

Run it as:
uvicorn services.ingest.main:app --port 8001 --no-access-log

The token is in the path, so the access log would store it. The app itself
must not log the token.
"""

from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse

from alertify.config import settings
from alertify.db.models.enums import PingKind
from alertify.db.session import session_factory
from alertify.pings import PingNotFound, PingRateLimiter, record_ping

app = FastAPI()
app.state.limiter = PingRateLimiter(
    per_minute=settings.ping_rate_limit_per_minute,
    burst=settings.ping_rate_limit_burst,
)


@app.get("/health")
async def health() -> PlainTextResponse:
    return PlainTextResponse("ok\n")


@app.get("/ping/{token}/start")
@app.post("/ping/{token}/start")
async def ping_start(token: str) -> PlainTextResponse:
    return await _record(token, PingKind.START)


@app.get("/ping/{token}/fail")
@app.post("/ping/{token}/fail")
async def ping_fail(token: str) -> PlainTextResponse:
    return await _record(token, PingKind.FAIL)


@app.get("/ping/{token}")
@app.post("/ping/{token}")
async def ping_success(token: str) -> PlainTextResponse:
    return await _record(token, PingKind.SUCCESS)


async def _record(token: str, kind: PingKind) -> PlainTextResponse:
    if not app.state.limiter.allow(token):
        return PlainTextResponse("Too many pings\n", status_code=429)
    async with session_factory() as session:
        try:
            await record_ping(session, token, kind, datetime.now(timezone.utc))
            await session.commit()
        except PingNotFound:
            await session.rollback()
            return PlainTextResponse("Ping token not found\n", status_code=404)
        except Exception:
            await session.rollback()
            raise
    return PlainTextResponse("ok\n")
