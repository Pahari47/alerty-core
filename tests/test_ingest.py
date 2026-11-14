"""Ping ingest HTTP. Requests go to the ingest app, not the dashboard API."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from alertify.auth.service import signup
from alertify.db.models.monitoring import Incident, Monitor, Ping
from alertify.db.session import session_factory
from alertify.monitors import create_monitor
from alertify.pings import PingRateLimiter
from services.ingest.main import app as ingest_app

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}


@pytest.fixture(autouse=True)
def _fresh_limiter() -> Iterator[None]:
    ingest_app.state.limiter = PingRateLimiter()
    yield


@pytest.fixture
async def ingest() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=ingest_app)
    async with AsyncClient(transport=transport, base_url="http://ingest") as client:
        yield client


async def _new_monitor(email: str, *, grace: int = 300) -> tuple[uuid.UUID, str]:
    async with session_factory() as session:
        created = await signup(session, "Ada", email, _PASSWORD)
        monitor = await create_monitor(
            session,
            created.workspace.id,
            name="Nightly backup",
            grace_period_seconds=grace,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=datetime.now(UTC),
        )
        monitor_id = monitor.id
        token = monitor.ping_token
        await session.commit()
    return monitor_id, token


async def _stored(monitor_id: uuid.UUID) -> dict[str, object]:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        return {
            "status": monitor.status,
            "next_expected_at": monitor.next_expected_at,
        }


async def _kinds(monitor_id: uuid.UUID) -> list[str]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Ping.kind)
                .where(Ping.monitor_id == monitor_id)
                .order_by(Ping.received_at, Ping.id)
            )
        ).all()
        return list(rows)


async def _ping_count(monitor_id: uuid.UUID) -> int:
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(Ping).where(Ping.monitor_id == monitor_id)
        )
        return int(count or 0)


async def _open_incident_count(monitor_id: uuid.UUID) -> int:
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(Incident)
            .where(
                Incident.monitor_id == monitor_id,
                Incident.resolved_at.is_(None),
            )
        )
        return int(count or 0)


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_success_on_a_new_monitor(ingest: AsyncClient, method: str) -> None:
    monitor_id, token = await _new_monitor(f"success-{method.lower()}@example.com")
    response = await ingest.request(method, f"/ping/{token}")
    assert response.status_code == 200
    assert response.text == "ok\n"
    assert response.headers["content-type"].startswith("text/plain")
    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert await _kinds(monitor_id) == ["success"]


async def test_start_after_success_keeps_the_monitor_up(ingest: AsyncClient) -> None:
    grace = 300
    monitor_id, token = await _new_monitor("start@example.com", grace=grace)
    success = await ingest.post(f"/ping/{token}")
    assert success.status_code == 200
    before = datetime.now(UTC)
    response = await ingest.post(f"/ping/{token}/start")
    after = datetime.now(UTC)
    assert response.status_code == 200
    assert response.text == "ok\n"
    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert await _kinds(monitor_id) == ["success", "start"]
    expected = stored["next_expected_at"]
    assert isinstance(expected, datetime)
    slack = timedelta(seconds=5)
    assert before + timedelta(seconds=grace) - slack <= expected
    assert expected <= after + timedelta(seconds=grace) + slack


async def test_fail_on_an_up_monitor_opens_one_incident(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("fail@example.com")
    up = await ingest.post(f"/ping/{token}")
    assert up.status_code == 200
    response = await ingest.post(f"/ping/{token}/fail")
    assert response.status_code == 200
    assert response.text == "ok\n"
    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert await _open_incident_count(monitor_id) == 1


async def test_unknown_token_returns_404_and_inserts_no_ping(ingest: AsyncClient) -> None:
    token = "not-a-real-ping-token-0123456789"
    assert len(token) >= 32
    response = await ingest.post(f"/ping/{token}")
    assert response.status_code == 404
    assert response.text == "Ping token not found\n"
    assert token not in response.text
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(Ping))
        assert count == 0


async def test_third_immediate_success_is_rate_limited(ingest: AsyncClient) -> None:
    ingest_app.state.limiter = PingRateLimiter(per_minute=60, burst=2)
    monitor_id, token = await _new_monitor("limited@example.com")
    first = await ingest.post(f"/ping/{token}")
    second = await ingest.post(f"/ping/{token}")
    third = await ingest.post(f"/ping/{token}")
    assert first.status_code == 200
    assert first.text == "ok\n"
    assert second.status_code == 200
    assert second.text == "ok\n"
    assert third.status_code == 429
    assert third.text == "Too many pings\n"
    assert third.headers["content-type"].startswith("text/plain")
    assert await _ping_count(monitor_id) == 2


async def test_health_returns_ok_without_a_token(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Used(PingRateLimiter):
        def allow(self, key: str) -> bool:
            raise AssertionError("health used the limiter")

    ingest_app.state.limiter = _Used()

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("health opened a database session")

    monkeypatch.setattr("services.ingest.main.session_factory", fail_open)
    response = await ingest.get("/health")
    assert response.status_code == 200
    assert response.text == "ok\n"
    assert response.headers["content-type"].startswith("text/plain")


async def test_valid_token_succeeds_without_a_session_cookie(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("nocookie@example.com")
    assert "alertify_session" not in ingest.cookies
    response = await ingest.get(f"/ping/{token}")
    assert response.status_code == 200
    assert response.text == "ok\n"
    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
