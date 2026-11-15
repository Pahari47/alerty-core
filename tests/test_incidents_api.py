"""GET /v1/monitors/{id}/incidents."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from httpx import AsyncClient
from sqlalchemy import select

from alertify.db.models.enums import PingKind
from alertify.db.models.monitoring import Incident
from alertify.db.session import session_factory
from alertify.pings import record_ping
from tests.conftest import _open_client

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_KEYS = {"id", "started_at", "resolved_at"}


def _monitor(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "Nightly backup",
        "grace_period_seconds": 300,
        "schedule": _INTERVAL,
    }
    payload.update(overrides)
    return payload


async def _signup(
    client: AsyncClient,
    *,
    name: str = "Ada",
    email: str = "ada@example.com",
) -> None:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": name, "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201


async def _record(token: str, entries: list[tuple[PingKind, datetime]]) -> None:
    async with session_factory() as session:
        for kind, when in entries:
            await record_ping(session, token, kind, when)
        await session.commit()


async def _stored(monitor_id: uuid.UUID) -> list[Incident]:
    async with session_factory() as session:
        rows = await session.scalars(
            select(Incident)
            .where(Incident.monitor_id == monitor_id)
            .order_by(Incident.started_at.desc(), Incident.id.desc())
        )
        return list(rows)


async def test_lists_open_and_recovered_incidents(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/monitors", json=_monitor())
    other = await client.post("/v1/monitors", json=_monitor(name="Other"))
    assert created.status_code == 201
    assert other.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])

    empty = await client.get(f"/v1/monitors/{monitor_id}/incidents")
    assert empty.status_code == 200
    assert empty.json() == []

    base = datetime(2026, 4, 1, tzinfo=UTC)
    entries: list[tuple[PingKind, datetime]] = []
    for index in range(20):
        entries.append((PingKind.FAIL, base + timedelta(minutes=2 * index)))
        entries.append((PingKind.SUCCESS, base + timedelta(minutes=2 * index + 1)))
    entries.append((PingKind.FAIL, base + timedelta(minutes=40)))
    await _record(str(created.json()["ping_token"]), entries)

    listed = await client.get(f"/v1/monitors/{monitor_id}/incidents")
    assert listed.status_code == 200
    body = listed.json()
    stored = await _stored(monitor_id)
    assert len(stored) == 21
    assert len(body) == 20
    assert body[0]["resolved_at"] is None
    assert body[1]["resolved_at"] is not None
    for item, row in zip(body, stored[:20], strict=True):
        assert set(item) == _KEYS
        assert item["id"] == str(row.id)
        started = datetime.fromisoformat(item["started_at"])
        assert started.tzinfo is not None
        assert started == row.started_at
        if row.resolved_at is None:
            assert item["resolved_at"] is None
        else:
            assert datetime.fromisoformat(item["resolved_at"]) == row.resolved_at
    assert str(stored[20].id) not in {item["id"] for item in body}
    assert body[0]["started_at"] > body[-1]["started_at"]

    untouched = await client.get(f"/v1/monitors/{other.json()['id']}/incidents")
    assert untouched.status_code == 200
    assert untouched.json() == []


async def test_other_workspace_monitor_incidents_are_not_found(client: AsyncClient) -> None:
    await _signup(client)
    async with _open_client() as other:
        await _signup(other, name="Bea", email="bea@example.com")
        created = await other.post("/v1/monitors", json=_monitor(name="Theirs"))
        assert created.status_code == 201
        await _record(
            str(created.json()["ping_token"]),
            [(PingKind.FAIL, datetime(2026, 4, 2, tzinfo=UTC))],
        )
        monitor_id = created.json()["id"]
        response = await client.get(f"/v1/monitors/{monitor_id}/incidents")
        assert response.status_code == 404
        assert response.json() == {"detail": "Monitor not found"}
        own = await other.get(f"/v1/monitors/{monitor_id}/incidents")
        assert own.status_code == 200
        assert own.json()[0]["resolved_at"] is None


async def test_incidents_require_a_session() -> None:
    async with _open_client() as anon:
        response = await anon.get(f"/v1/monitors/{uuid.uuid4()}/incidents")
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
