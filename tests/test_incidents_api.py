"""GET /v1/monitors/{id}/incidents."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from alertify.db.models.enums import PingKind
from alertify.db.models.monitoring import Incident, Monitor
from alertify.db.session import session_factory
from alertify.pings import record_ping
from tests.conftest import _open_client, confirm_signup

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
    await confirm_signup(client, email)


async def _record(token: str, entries: list[tuple[PingKind, datetime]]) -> None:
    async with session_factory() as session:
        for kind, when in entries:
            await record_ping(session, token, kind, when)
        await session.commit()


class _Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self, tz: timezone | None = None) -> datetime:
        return self.moment


async def _create(client: AsyncClient) -> tuple[uuid.UUID, uuid.UUID]:
    await _signup(client)
    created = await client.post("/v1/monitors", json=_monitor())
    assert created.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    async with session_factory() as session:
        row = await session.get(Monitor, monitor_id)
        assert row is not None
        return row.workspace_id, monitor_id


async def _insert(
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    spans: list[tuple[datetime, datetime | None]],
) -> None:
    async with session_factory() as session:
        for started_at, resolved_at in spans:
            session.add(
                Incident(
                    workspace_id=workspace_id,
                    monitor_id=monitor_id,
                    started_at=started_at,
                    resolved_at=resolved_at,
                )
            )
        await session.commit()


async def _at(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    monitor_id: uuid.UUID,
    moment: datetime,
) -> dict[str, object]:
    monkeypatch.setattr("services.api.routers.monitors.datetime", _Clock(moment))
    response = await client.get(f"/v1/monitors/{monitor_id}/incidents")
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, dict)
    return body


def _summary(body: dict[str, object], name: str) -> dict[str, object]:
    month = body[name]
    assert isinstance(month, dict)
    assert set(month) == {
        "starts_at",
        "incident_count",
        "downtime_seconds",
        "uptime_percent",
    }
    return month


def _instant(value: object) -> datetime:
    assert isinstance(value, str)
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None
    return parsed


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
    assert set(empty.json()) == {"current_month", "previous_month", "incidents"}
    assert empty.json()["incidents"] == []
    assert empty.json()["current_month"]["incident_count"] == 0
    assert empty.json()["current_month"]["downtime_seconds"] == 0
    assert empty.json()["current_month"]["uptime_percent"] == 100.0
    assert empty.json()["previous_month"]["incident_count"] == 0
    assert empty.json()["previous_month"]["downtime_seconds"] == 0
    assert empty.json()["previous_month"]["uptime_percent"] == 100.0

    base = datetime(2026, 4, 1, tzinfo=UTC)
    entries: list[tuple[PingKind, datetime]] = []
    for index in range(20):
        entries.append((PingKind.FAIL, base + timedelta(minutes=2 * index)))
        entries.append((PingKind.SUCCESS, base + timedelta(minutes=2 * index + 1)))
    entries.append((PingKind.FAIL, base + timedelta(minutes=40)))
    await _record(str(created.json()["ping_token"]), entries)

    listed = await client.get(f"/v1/monitors/{monitor_id}/incidents")
    assert listed.status_code == 200
    body = listed.json()["incidents"]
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
    assert untouched.json()["incidents"] == []
    assert untouched.json()["current_month"]["incident_count"] == 0
    assert untouched.json()["current_month"]["downtime_seconds"] == 0
    assert untouched.json()["current_month"]["uptime_percent"] == 100.0
    assert untouched.json()["previous_month"]["incident_count"] == 0
    assert untouched.json()["previous_month"]["downtime_seconds"] == 0
    assert untouched.json()["previous_month"]["uptime_percent"] == 100.0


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
        assert own.json()["incidents"][0]["resolved_at"] is None


async def test_incidents_require_a_session() -> None:
    async with _open_client() as anon:
        response = await anon.get(f"/v1/monitors/{uuid.uuid4()}/incidents")
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}


async def test_no_incidents_are_full_uptime_for_both_utc_months(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, monitor_id = await _create(client)
    body = await _at(client, monkeypatch, monitor_id, datetime(2026, 1, 4, 8, 30, tzinfo=UTC))
    assert body["incidents"] == []
    current = _summary(body, "current_month")
    previous = _summary(body, "previous_month")
    assert _instant(current["starts_at"]) == datetime(2026, 1, 1, tzinfo=UTC)
    assert current["incident_count"] == 0
    assert current["downtime_seconds"] == 0
    assert current["uptime_percent"] == 100.0
    assert _instant(previous["starts_at"]) == datetime(2025, 12, 1, tzinfo=UTC)
    assert previous["incident_count"] == 0
    assert previous["downtime_seconds"] == 0
    assert previous["uptime_percent"] == 100.0


async def test_one_hour_this_month_leaves_the_previous_month_up(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id, monitor_id = await _create(client)
    other = await client.post("/v1/monitors", json=_monitor(name="Other"))
    assert other.status_code == 201
    now = datetime(2026, 11, 18, 15, tzinfo=UTC)
    await _insert(
        workspace_id,
        monitor_id,
        [
            (datetime(2026, 8, 1, tzinfo=UTC), datetime(2026, 8, 1, 5, tzinfo=UTC)),
            (datetime(2026, 11, 18, 14, tzinfo=UTC), now),
        ],
    )
    await _insert(
        workspace_id,
        uuid.UUID(other.json()["id"]),
        [(datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 2, tzinfo=UTC))],
    )

    body = await _at(client, monkeypatch, monitor_id, now)
    current = _summary(body, "current_month")
    previous = _summary(body, "previous_month")
    assert _instant(current["starts_at"]) == datetime(2026, 11, 1, tzinfo=UTC)
    assert current["incident_count"] == 1
    assert current["downtime_seconds"] == 3600
    assert current["uptime_percent"] == 99.9
    assert current["uptime_percent"] < 100
    assert _instant(previous["starts_at"]) == datetime(2026, 10, 1, tzinfo=UTC)
    assert previous["incident_count"] == 0
    assert previous["downtime_seconds"] == 0
    assert previous["uptime_percent"] == 100.0
    incidents = body["incidents"]
    assert isinstance(incidents, list)
    assert len(incidents) == 2
    assert _instant(incidents[0]["started_at"]) == datetime(2026, 11, 18, 14, tzinfo=UTC)


async def test_open_incident_downtime_grows_when_read_later(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id, monitor_id = await _create(client)
    started = datetime(2026, 11, 10, 8, tzinfo=UTC)
    await _insert(workspace_id, monitor_id, [(started, None)])
    earlier = datetime(2026, 11, 10, 10, tzinfo=UTC)
    later = datetime(2026, 11, 10, 12, 30, tzinfo=UTC)

    first = await _at(client, monkeypatch, monitor_id, earlier)
    second = await _at(client, monkeypatch, monitor_id, later)
    assert first["current_month"]["incident_count"] == 1
    assert first["current_month"]["downtime_seconds"] == 7200
    assert second["current_month"]["downtime_seconds"] == 16200
    assert second["current_month"]["downtime_seconds"] > first["current_month"]["downtime_seconds"]
    assert first["previous_month"]["downtime_seconds"] == 0
    assert second["previous_month"]["downtime_seconds"] == 0
    assert second["previous_month"]["uptime_percent"] == 100.0
    assert first["incidents"][0]["resolved_at"] is None
    assert second["incidents"][0]["resolved_at"] is None


async def test_an_incident_crossing_the_month_boundary_is_split(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id, monitor_id = await _create(client)
    await _insert(
        workspace_id,
        monitor_id,
        [(datetime(2026, 10, 31, 22, tzinfo=UTC), datetime(2026, 11, 1, 3, tzinfo=UTC))],
    )
    body = await _at(client, monkeypatch, monitor_id, datetime(2026, 11, 18, 12, tzinfo=UTC))
    current = _summary(body, "current_month")
    previous = _summary(body, "previous_month")
    assert current["incident_count"] == 1
    assert current["downtime_seconds"] == 3 * 3600
    assert current["uptime_percent"] == 99.6
    assert previous["incident_count"] == 1
    assert previous["downtime_seconds"] == 2 * 3600
    assert previous["uptime_percent"] == 99.7
    assert current["downtime_seconds"] + previous["downtime_seconds"] == 5 * 3600


async def test_uptime_uses_the_full_calendar_month(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id, monitor_id = await _create(client)
    await _insert(
        workspace_id,
        monitor_id,
        [(datetime(2024, 2, 1, tzinfo=UTC), datetime(2024, 2, 15, tzinfo=UTC))],
    )
    body = await _at(client, monkeypatch, monitor_id, datetime(2024, 2, 20, 12, tzinfo=UTC))
    current = _summary(body, "current_month")
    previous = _summary(body, "previous_month")
    assert _instant(current["starts_at"]) == datetime(2024, 2, 1, tzinfo=UTC)
    assert current["incident_count"] == 1
    assert current["downtime_seconds"] == 14 * 86400
    assert current["uptime_percent"] == 51.7
    assert _instant(previous["starts_at"]) == datetime(2024, 1, 1, tzinfo=UTC)
    assert previous["incident_count"] == 0
    assert previous["uptime_percent"] == 100.0


async def test_a_short_overlap_still_counts_when_seconds_truncate_to_zero(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id, monitor_id = await _create(client)
    started = datetime(2026, 11, 18, 14, tzinfo=UTC)
    await _insert(
        workspace_id,
        monitor_id,
        [(started, started + timedelta(milliseconds=400))],
    )
    body = await _at(client, monkeypatch, monitor_id, datetime(2026, 11, 18, 15, tzinfo=UTC))
    current = _summary(body, "current_month")
    assert current["incident_count"] == 1
    assert current["downtime_seconds"] == 0
    assert current["uptime_percent"] == 100.0


async def test_downtime_truncates_a_partial_second(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id, monitor_id = await _create(client)
    await _insert(
        workspace_id,
        monitor_id,
        [
            (
                datetime(2026, 11, 18, 14, 59, 58, 100000, tzinfo=UTC),
                datetime(2026, 11, 18, 15, tzinfo=UTC),
            )
        ],
    )
    body = await _at(client, monkeypatch, monitor_id, datetime(2026, 11, 18, 15, tzinfo=UTC))
    current = _summary(body, "current_month")
    assert current["incident_count"] == 1
    assert current["downtime_seconds"] == 1
    assert current["uptime_percent"] == 100.0


async def test_summary_counts_overlaps_beyond_the_latest_20(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id, monitor_id = await _create(client)
    origin = datetime(2026, 11, 2, tzinfo=UTC)
    await _insert(
        workspace_id,
        monitor_id,
        [
            (origin + timedelta(hours=index), origin + timedelta(hours=index + 1))
            for index in range(21)
        ],
    )
    body = await _at(client, monkeypatch, monitor_id, datetime(2026, 11, 18, 15, tzinfo=UTC))
    current = _summary(body, "current_month")
    previous = _summary(body, "previous_month")
    assert current["incident_count"] == 21
    assert current["downtime_seconds"] == 21 * 3600
    assert current["uptime_percent"] == 97.1
    assert previous["incident_count"] == 0
    assert previous["downtime_seconds"] == 0
    assert previous["uptime_percent"] == 100.0
    incidents = body["incidents"]
    assert isinstance(incidents, list)
    assert len(incidents) == 20
    listed = [_instant(item["started_at"]) for item in incidents]
    assert listed[0] == origin + timedelta(hours=20)
    assert listed[-1] == origin + timedelta(hours=1)
    assert origin not in listed
    assert listed == sorted(listed, reverse=True)
