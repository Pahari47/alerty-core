"""GET /v1/monitors/{id}/pings."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from httpx import AsyncClient
from sqlalchemy import select

from alertify.db.models.enums import PingKind
from alertify.db.models.monitoring import Ping
from alertify.db.session import session_factory
from alertify.pings import record_ping
from tests.conftest import _open_client, confirm_signup

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_KINDS = (PingKind.SUCCESS, PingKind.START, PingKind.FAIL)
_KEYS = {"id", "kind", "received_at", "body", "duration_ms", "exit_code"}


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
    await confirm_signup(client, email)


async def _record(token: str, entries: list[tuple[PingKind, datetime]]) -> None:
    async with session_factory() as session:
        for kind, when in entries:
            await record_ping(session, token, kind, when)
        await session.commit()


async def _stored(monitor_id: uuid.UUID) -> list[Ping]:
    async with session_factory() as session:
        rows = await session.scalars(
            select(Ping)
            .where(Ping.monitor_id == monitor_id)
            .order_by(Ping.received_at.desc(), Ping.id.desc())
        )
        return list(rows)


async def test_lists_newest_pings_and_caps_at_50(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/monitors", json=_monitor())
    other = await client.post("/v1/monitors", json=_monitor(name="Other"))
    assert created.status_code == 201
    assert other.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    token = str(created.json()["ping_token"])

    empty = await client.get(f"/v1/monitors/{monitor_id}/pings")
    assert empty.status_code == 200
    assert empty.json() == []

    # Inside the default retention window. The list omits older rows.
    base = datetime.now(UTC) - timedelta(seconds=50)
    entries = [(_KINDS[index % 3], base + timedelta(seconds=index)) for index in range(51)]
    await _record(token, entries)

    listed = await client.get(f"/v1/monitors/{monitor_id}/pings")
    assert listed.status_code == 200
    body = listed.json()
    stored = await _stored(monitor_id)
    assert len(stored) == 51
    assert len(body) == 50
    assert [row.kind for row in stored[:50]] == [item["kind"] for item in body]
    assert {"success", "start", "fail"} <= {item["kind"] for item in body}
    for item, row in zip(body, stored[:50], strict=True):
        assert set(item) == _KEYS
        assert "rid" not in item
        assert item["body"] is None
        assert item["duration_ms"] is None or isinstance(item["duration_ms"], int)
        assert item["exit_code"] is None
        assert item["id"] == str(row.id)
        received = datetime.fromisoformat(item["received_at"])
        assert received.tzinfo is not None
        assert received == row.received_at
    assert str(stored[50].id) not in {item["id"] for item in body}
    assert body[0]["received_at"] > body[-1]["received_at"]

    untouched = await client.get(f"/v1/monitors/{other.json()['id']}/pings")
    assert untouched.status_code == 200
    assert untouched.json() == []


async def test_other_workspace_monitor_pings_are_not_found(client: AsyncClient) -> None:
    await _signup(client)
    async with _open_client() as other:
        await _signup(other, name="Bea", email="bea@example.com")
        created = await other.post("/v1/monitors", json=_monitor(name="Theirs"))
        assert created.status_code == 201
        await _record(
            str(created.json()["ping_token"]),
            [(PingKind.FAIL, datetime.now(UTC))],
        )
        monitor_id = created.json()["id"]
        response = await client.get(f"/v1/monitors/{monitor_id}/pings")
        assert response.status_code == 404
        assert response.json() == {"detail": "Monitor not found"}
        own = await other.get(f"/v1/monitors/{monitor_id}/pings")
        assert own.status_code == 200
        assert len(own.json()) == 1
        assert own.json()[0]["kind"] == "fail"


async def test_list_returns_duration_ms_and_omits_rid(client: AsyncClient) -> None:
    await _signup(client, email="duration@example.com")
    created = await client.post("/v1/monitors", json=_monitor())
    assert created.status_code == 201
    monitor_id = created.json()["id"]
    token = str(created.json()["ping_token"])
    rid = uuid.UUID("550e8400-e29b-41d4-a716-446655440000")
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=5)
    done = start + timedelta(seconds=2, microseconds=1500)
    async with session_factory() as session:
        await record_ping(session, token, PingKind.START, start, rid=rid)
        await record_ping(session, token, PingKind.SUCCESS, done, rid=rid)
        await session.commit()

    listed = await client.get(f"/v1/monitors/{monitor_id}/pings")
    assert listed.status_code == 200
    body = listed.json()
    assert [row["kind"] for row in body] == ["success", "start"]
    assert body[0]["duration_ms"] == 2001
    assert body[1]["duration_ms"] is None
    for row in body:
        assert set(row) == _KEYS
        assert "rid" not in row
        assert row["body"] is None
        assert row["exit_code"] is None


async def test_list_returns_exit_code_and_omits_rid(client: AsyncClient) -> None:
    await _signup(client, email="exit-list@example.com")
    created = await client.post("/v1/monitors", json=_monitor())
    assert created.status_code == 201
    monitor_id = created.json()["id"]
    token = str(created.json()["ping_token"])
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=5)
    async with session_factory() as session:
        await record_ping(session, token, PingKind.SUCCESS, start)
        await record_ping(
            session,
            token,
            PingKind.FAIL,
            start + timedelta(seconds=1),
            exit_code=1,
            body="disk full",
        )
        await record_ping(
            session,
            token,
            PingKind.SUCCESS,
            start + timedelta(seconds=2),
            exit_code=0,
        )
        await session.commit()

    listed = await client.get(f"/v1/monitors/{monitor_id}/pings")
    assert listed.status_code == 200
    body = listed.json()
    assert [(row["kind"], row["exit_code"]) for row in body] == [
        ("success", 0),
        ("fail", 1),
        ("success", None),
    ]
    assert body[1]["body"] == "disk full"
    for row in body:
        assert set(row) == _KEYS
        assert "rid" not in row


async def test_pings_require_a_session() -> None:
    async with _open_client() as anon:
        response = await anon.get(f"/v1/monitors/{uuid.uuid4()}/pings")
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
