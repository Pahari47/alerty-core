"""Derived running label on monitor reads. Status stays stored."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import signup
from alertify.db.models.delivery import Event
from alertify.db.models.enums import PingKind
from alertify.db.models.monitoring import Incident, Monitor, Ping
from alertify.db.session import engine, session_factory
from alertify.monitors import create_monitor, get_monitor, running_by_monitor
from alertify.pings import PingRateLimiter, record_ping
from services.ingest.main import app as ingest_app
from tests.conftest import confirm_signup
from services.worker.main import run_pass

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_GRACE = 300
_RID_A = "11111111-1111-4111-8111-111111111111"
_RID_B = "22222222-2222-4222-8222-222222222222"
_FROZEN = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fresh_limiter() -> Iterator[None]:
    ingest_app.state.limiter = PingRateLimiter()
    ingest_app.state.ip_limiter = PingRateLimiter(per_minute=1_000_000, burst=1_000_000)
    ingest_app.state.process_limiter = PingRateLimiter(per_minute=1_000_000, burst=1_000_000)
    yield


@pytest.fixture
async def ingest() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=ingest_app)
    async with AsyncClient(transport=transport, base_url="http://ingest") as client:
        yield client


def _body(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "Nightly backup",
        "grace_period_seconds": _GRACE,
        "schedule": _INTERVAL,
    }
    payload.update(overrides)
    return payload


async def _signup(client: AsyncClient, email: str) -> None:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    await confirm_signup(client, email)


async def _create(client: AsyncClient, **overrides: object) -> dict[str, object]:
    response = await client.post("/v1/monitors", json=_body(**overrides))
    assert response.status_code == 201
    body = response.json()
    assert isinstance(body, dict)
    return body


async def _get(client: AsyncClient, monitor_id: object) -> dict[str, object]:
    response = await client.get(f"/v1/monitors/{monitor_id}")
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, dict)
    return body


async def _listed(client: AsyncClient) -> dict[str, dict[str, object]]:
    response = await client.get("/v1/monitors")
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list)
    return {str(row["id"]): row for row in body}


async def _open_incidents(monitor_id: uuid.UUID) -> int:
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(Incident)
            .where(Incident.monitor_id == monitor_id, Incident.resolved_at.is_(None))
        )
        return int(count or 0)


async def _down_payloads(monitor_id: uuid.UUID) -> list[dict[str, object]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Event)
                .where(Event.monitor_id == monitor_id, Event.type == "monitor.down")
                .order_by(Event.created_at, Event.id)
            )
        ).all()
        return [dict(row.payload) for row in rows]


async def _shift_clock(monitor_id: uuid.UUID, seconds: int) -> None:
    """Move this monitor's pings and deadline back together, keeping their order."""
    delta = timedelta(seconds=seconds)
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        if monitor.next_expected_at is not None:
            monitor.next_expected_at -= delta
        pings = (
            await session.scalars(select(Ping).where(Ping.monitor_id == monitor_id))
        ).all()
        assert pings
        for ping in pings:
            ping.received_at -= delta
        await session.commit()


async def _set_ping_times(
    monitor_id: uuid.UUID,
    times: list[tuple[str, datetime]],
) -> None:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Ping)
                .where(Ping.monitor_id == monitor_id)
                .order_by(Ping.received_at, Ping.id)
            )
        ).all()
        assert [(row.kind, row.received_at) for row in rows]
        assert [row.kind for row in rows] == [kind for kind, _ in times]
        for row, (_, when) in zip(rows, times):
            row.received_at = when
        await session.commit()


async def test_start_on_a_new_monitor_is_running(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-new@example.com")
    created = await _create(client)
    quiet = await _create(client, name="Quiet")
    assert created["status"] == "new"
    assert created["running"] is False
    assert created["last_ping_at"] is None

    started = await ingest.post(f"/ping/{created['ping_token']}/start")
    assert started.status_code == 200
    body = await _get(client, created["id"])
    assert body["status"] == "new"
    assert body["running"] is True
    assert body["last_ping_at"] is None
    assert body["next_expected_at"] is not None

    listed = await _listed(client)
    assert listed[str(created["id"])]["status"] == "new"
    assert listed[str(created["id"])]["running"] is True
    assert listed[str(quiet["id"])]["status"] == "new"
    assert listed[str(quiet["id"])]["running"] is False


async def test_start_on_an_up_monitor_is_running(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-up@example.com")
    created = await _create(client)
    token = str(created["ping_token"])
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    before = await _get(client, created["id"])
    assert before["status"] == "up"
    assert before["running"] is False

    assert (await ingest.post(f"/ping/{token}/start")).status_code == 200
    body = await _get(client, created["id"])
    assert body["status"] == "up"
    assert body["running"] is True
    assert body["last_ping_at"] == before["last_ping_at"]
    listed = await _listed(client)
    assert listed[str(created["id"])]["running"] is True
    assert listed[str(created["id"])]["status"] == "up"


async def test_same_rid_success_clears_running(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-same-rid@example.com")
    created = await _create(client)
    token = str(created["ping_token"])
    assert (await ingest.post(f"/ping/{token}/start", params={"rid": _RID_A})).status_code == 200
    assert (await _get(client, created["id"]))["running"] is True

    finished = await ingest.post(f"/ping/{token}", params={"rid": _RID_A})
    assert finished.status_code == 200
    body = await _get(client, created["id"])
    assert body["status"] == "up"
    assert body["running"] is False
    assert (await _listed(client))[str(created["id"])]["running"] is False


async def test_null_rid_success_clears_a_started_run(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-null-success@example.com")
    created = await _create(client)
    token = str(created["ping_token"])
    assert (await ingest.post(f"/ping/{token}/start", params={"rid": _RID_A})).status_code == 200
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    body = await _get(client, created["id"])
    assert body["status"] == "up"
    assert body["running"] is False


async def test_null_rid_matches_a_null_start(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-null-pair@example.com")
    created = await _create(client)
    token = str(created["ping_token"])
    assert (await ingest.post(f"/ping/{token}/start")).status_code == 200
    assert (await _get(client, created["id"]))["running"] is True
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    body = await _get(client, created["id"])
    assert body["status"] == "up"
    assert body["running"] is False


async def test_newer_start_stays_open_after_an_older_rid_succeeds(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-newer-start@example.com")
    created = await _create(client)
    token = str(created["ping_token"])
    assert (await ingest.post(f"/ping/{token}/start", params={"rid": _RID_A})).status_code == 200
    assert (await ingest.post(f"/ping/{token}/start", params={"rid": _RID_B})).status_code == 200
    assert (await ingest.post(f"/ping/{token}", params={"rid": _RID_A})).status_code == 200
    body = await _get(client, created["id"])
    assert body["status"] == "up"
    assert body["running"] is True


async def test_only_the_latest_start_counts(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-latest-only@example.com")
    created = await _create(client)
    token = str(created["ping_token"])
    assert (await ingest.post(f"/ping/{token}/start", params={"rid": _RID_A})).status_code == 200
    assert (await ingest.post(f"/ping/{token}/start", params={"rid": _RID_B})).status_code == 200
    assert (await ingest.post(f"/ping/{token}", params={"rid": _RID_B})).status_code == 200
    body = await _get(client, created["id"])
    assert body["status"] == "up"
    assert body["running"] is False


async def test_different_rid_and_a_log_do_not_clear_running(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-keep-looking@example.com")
    created = await _create(client)
    token = str(created["ping_token"])
    assert (await ingest.post(f"/ping/{token}/start", params={"rid": _RID_A})).status_code == 200
    assert (await ingest.post(f"/ping/{token}", params={"rid": _RID_B})).status_code == 200
    body = await _get(client, created["id"])
    assert body["status"] == "up"
    assert body["running"] is True

    logged = await ingest.post(f"/ping/{token}/log", params={"rid": _RID_A})
    assert logged.status_code == 200
    still = await _get(client, created["id"])
    assert still["status"] == "up"
    assert still["running"] is True

    assert (await ingest.post(f"/ping/{token}", params={"rid": _RID_A})).status_code == 200
    closed = await _get(client, created["id"])
    assert closed["status"] == "up"
    assert closed["running"] is False


async def test_running_uses_the_start_grace_not_the_schedule_deadline(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-grace-window@example.com")
    created = await _create(client)
    monitor_id = uuid.UUID(str(created["id"]))
    token = str(created["ping_token"])
    assert (await ingest.post(f"/ping/{token}/start", params={"rid": _RID_A})).status_code == 200
    assert (await ingest.post(f"/ping/{token}", params={"rid": _RID_B})).status_code == 200
    open_run = await _get(client, created["id"])
    assert open_run["running"] is True
    assert open_run["status"] == "up"
    deadline = datetime.fromisoformat(str(open_run["next_expected_at"]))
    assert deadline > datetime.now(UTC) + timedelta(minutes=10)

    placed = datetime.now(UTC) - timedelta(seconds=_GRACE + 100)
    await _set_ping_times(
        monitor_id,
        [("start", placed), ("success", placed + timedelta(seconds=1))],
    )
    aged = await _get(client, created["id"])
    assert aged["running"] is False
    assert aged["status"] == "up"
    assert aged["next_expected_at"] == open_run["next_expected_at"]
    assert await _open_incidents(monitor_id) == 0
    assert await run_pass() == 0
    left = await _get(client, created["id"])
    assert left["status"] == "up"
    assert left["running"] is False
    assert await _open_incidents(monitor_id) == 0


async def test_fail_clears_running_and_opens_one_incident(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-fail@example.com")
    created = await _create(client)
    monitor_id = uuid.UUID(str(created["id"]))
    token = str(created["ping_token"])
    assert (await ingest.post(f"/ping/{token}/start", params={"rid": _RID_A})).status_code == 200
    assert (await _get(client, created["id"]))["running"] is True

    failed = await ingest.post(f"/ping/{token}/fail", params={"rid": _RID_B})
    assert failed.status_code == 200
    body = await _get(client, created["id"])
    assert body["status"] == "down"
    assert body["running"] is False
    assert (await _listed(client))[str(created["id"])]["running"] is False
    assert await _open_incidents(monitor_id) == 1
    assert await _down_payloads(monitor_id) == [{"from_status": "new"}]
    incidents = await client.get(f"/v1/monitors/{monitor_id}/incidents")
    assert incidents.status_code == 200
    listed = incidents.json()["incidents"]
    assert len(listed) == 1
    assert listed[0]["resolved_at"] is None


@pytest.mark.parametrize("make_up", [False, True])
async def test_past_grace_lets_the_worker_mark_a_new_or_up_monitor_down(
    client: AsyncClient,
    ingest: AsyncClient,
    make_up: bool,
) -> None:
    await _signup(client, f"running-grace-{make_up}@example.com")
    created = await _create(client)
    monitor_id = uuid.UUID(str(created["id"]))
    token = str(created["ping_token"])
    if make_up:
        assert (await ingest.post(f"/ping/{token}")).status_code == 200
    assert (await ingest.post(f"/ping/{token}/start")).status_code == 200
    assert (await _get(client, created["id"]))["running"] is True
    assert (await _get(client, created["id"]))["status"] == ("up" if make_up else "new")

    await _shift_clock(monitor_id, _GRACE + 90)
    aged = await _get(client, created["id"])
    assert aged["running"] is False
    assert aged["status"] == ("up" if make_up else "new")
    assert await _open_incidents(monitor_id) == 0

    assert await run_pass() == 1
    down = await _get(client, created["id"])
    assert down["status"] == "down"
    assert down["running"] is False
    assert await _open_incidents(monitor_id) == 1
    assert await _down_payloads(monitor_id) == [{"from_status": "up" if make_up else "new"}]
    assert await run_pass() == 0
    assert await _open_incidents(monitor_id) == 1
    assert (await _get(client, created["id"]))["status"] == "down"


async def test_past_grace_on_a_down_monitor_stays_down(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-already-down@example.com")
    created = await _create(client)
    monitor_id = uuid.UUID(str(created["id"]))
    token = str(created["ping_token"])
    assert (await ingest.post(f"/ping/{token}/fail")).status_code == 200
    assert await _open_incidents(monitor_id) == 1
    assert (await ingest.post(f"/ping/{token}/start")).status_code == 200
    started = await _get(client, created["id"])
    assert started["status"] == "down"
    assert started["running"] is True

    await _shift_clock(monitor_id, _GRACE + 90)
    aged = await _get(client, created["id"])
    assert aged["status"] == "down"
    assert aged["running"] is False
    assert await _open_incidents(monitor_id) == 1
    assert await run_pass() == 0
    left = await _get(client, created["id"])
    assert left["status"] == "down"
    assert left["running"] is False
    assert await _open_incidents(monitor_id) == 1
    assert await _down_payloads(monitor_id) == [{"from_status": "new"}]


async def test_a_paused_monitor_is_not_running(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-paused@example.com")
    created = await _create(client)
    paused = await client.post(f"/v1/monitors/{created['id']}/pause")
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"
    assert paused.json()["running"] is False

    assert (await ingest.post(f"/ping/{created['ping_token']}/start")).status_code == 200
    body = await _get(client, created["id"])
    assert body["status"] == "paused"
    assert body["running"] is False
    assert body["last_ping_at"] is None
    assert body["next_expected_at"] is None
    assert (await _listed(client))[str(created["id"])]["running"] is False

    resumed = await client.post(f"/v1/monitors/{created['id']}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "new"
    assert resumed.json()["running"] is True


async def test_write_routes_return_running(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-routes@example.com")
    created = await _create(client)
    assert created["running"] is False
    monitor_id = created["id"]

    renamed = await client.patch(f"/v1/monitors/{monitor_id}", json={"name": "Renamed"})
    assert renamed.status_code == 200
    assert renamed.json()["running"] is False
    assert renamed.json()["status"] == "new"

    channels = await client.put(
        f"/v1/monitors/{monitor_id}/channels",
        json={"channel_ids": []},
    )
    assert channels.status_code == 200
    assert channels.json()["running"] is False
    assert channels.json()["channels_customized"] is True

    assert (await ingest.post(f"/ping/{created['ping_token']}/start")).status_code == 200
    renamed_again = await client.patch(f"/v1/monitors/{monitor_id}", json={"name": "Still"})
    assert renamed_again.status_code == 200
    assert renamed_again.json()["status"] == "new"
    assert renamed_again.json()["running"] is True
    channels_again = await client.put(
        f"/v1/monitors/{monitor_id}/channels",
        json={"channel_ids": []},
    )
    assert channels_again.status_code == 200
    assert channels_again.json()["running"] is True

    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"
    assert paused.json()["running"] is False


async def test_badge_status_ignores_a_running_monitor(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "running-badge@example.com")
    created = await _create(client, name="Nightly backup")
    token = str(created["badge_token"])
    before = await client.get(f"/badge/{token}", params={"format": "json"})
    assert before.status_code == 200
    assert before.json() == {"label": "Nightly backup", "status": "up"}

    assert (await ingest.post(f"/ping/{created['ping_token']}/start")).status_code == 200
    assert (await _get(client, created["id"]))["running"] is True
    assert (await _get(client, created["id"]))["status"] == "new"
    after = await client.get(f"/badge/{token}", params={"format": "json"})
    assert after.status_code == 200
    assert after.json() == {"label": "Nightly backup", "status": "up"}
    assert set(after.json()) == {"label", "status"}


async def _owned_monitor(session: AsyncSession, email: str) -> Monitor:
    created = await signup(session, "Ada", email, _PASSWORD)
    return await create_monitor(
        session,
        created.workspace.id,
        name="Nightly backup",
        grace_period_seconds=_GRACE,
        project_id=None,
        tags=[],
        schedule=_INTERVAL,
        now=_FROZEN,
    )


async def test_running_is_false_when_now_reaches_the_grace_instant() -> None:
    async with session_factory() as session:
        monitor = await _owned_monitor(session, "running-boundary@example.com")
        await record_ping(session, monitor.ping_token, PingKind.START, _FROZEN)
        await session.commit()
        loaded = await get_monitor(session, monitor.workspace_id, monitor.id)
        inside = await running_by_monitor(
            session,
            monitor.workspace_id,
            [loaded],
            _FROZEN + timedelta(seconds=_GRACE - 1),
        )
        edge = await running_by_monitor(
            session,
            monitor.workspace_id,
            [loaded],
            _FROZEN + timedelta(seconds=_GRACE),
        )
        assert inside[monitor.id] is True
        assert edge[monitor.id] is False


async def test_running_read_is_one_workspace_scoped_query() -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "running-query@example.com", _PASSWORD)
        monitors: list[Monitor] = []
        for index in range(3):
            monitor = await create_monitor(
                session,
                created.workspace.id,
                name=f"Job {index}",
                grace_period_seconds=_GRACE,
                project_id=None,
                tags=[],
                schedule=_INTERVAL,
                now=_FROZEN,
            )
            monitors.append(monitor)
            for _ in range(6):
                await record_ping(session, monitor.ping_token, PingKind.LOG, _FROZEN)
            await record_ping(
                session,
                monitor.ping_token,
                PingKind.START,
                _FROZEN + timedelta(seconds=1),
            )
        await session.commit()
        loaded = [
            await get_monitor(session, created.workspace.id, monitor.id) for monitor in monitors
        ]

        statements: list[str] = []

        def _capture(*args: object) -> None:
            statement = args[2]
            assert isinstance(statement, str)
            statements.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", _capture)
        try:
            flags = await running_by_monitor(
                session,
                created.workspace.id,
                loaded,
                _FROZEN + timedelta(seconds=2),
            )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _capture)

    assert flags == {monitor.id: True for monitor in monitors}
    ping_sql = [statement for statement in statements if "pings" in statement.lower()]
    assert len(ping_sql) == 1
    assert ping_sql[0].lower().count("workspace_id") >= 2


async def test_a_ping_from_another_workspace_does_not_close_the_run() -> None:
    async with session_factory() as session:
        owner = await signup(session, "Ada", "running-owner@example.com", _PASSWORD)
        monitor = await create_monitor(
            session,
            owner.workspace.id,
            name="Nightly backup",
            grace_period_seconds=_GRACE,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=_FROZEN,
        )
        await record_ping(session, monitor.ping_token, PingKind.START, _FROZEN)
        other = await signup(session, "Bea", "running-other@example.com", _PASSWORD)
        session.add(
            Ping(
                workspace_id=other.workspace.id,
                monitor_id=monitor.id,
                kind=PingKind.FAIL.value,
                received_at=_FROZEN + timedelta(seconds=2),
            )
        )
        await session.commit()
        loaded = await get_monitor(session, owner.workspace.id, monitor.id)
        moment = _FROZEN + timedelta(seconds=3)
        owned = await running_by_monitor(session, owner.workspace.id, [loaded], moment)
        foreign = await running_by_monitor(session, other.workspace.id, [loaded], moment)
        assert owned[monitor.id] is True
        assert foreign[monitor.id] is False


async def test_the_later_id_wins_when_start_times_match() -> None:
    async with session_factory() as session:
        monitor = await _owned_monitor(session, "running-tie@example.com")
        older_rid = uuid.UUID(_RID_A)
        newer_rid = uuid.UUID(_RID_B)
        session.add(
            Ping(
                workspace_id=monitor.workspace_id,
                monitor_id=monitor.id,
                kind=PingKind.START.value,
                received_at=_FROZEN,
                rid=older_rid,
            )
        )
        session.add(
            Ping(
                workspace_id=monitor.workspace_id,
                monitor_id=monitor.id,
                kind=PingKind.START.value,
                received_at=_FROZEN,
                rid=newer_rid,
            )
        )
        await session.flush()
        rows = (
            await session.scalars(select(Ping).where(Ping.monitor_id == monitor.id))
        ).all()
        assert len(rows) == 2
        latest = max(rows, key=lambda row: row.id)
        older = min(rows, key=lambda row: row.id)
        assert latest.id != older.id
        await record_ping(
            session,
            monitor.ping_token,
            PingKind.SUCCESS,
            _FROZEN + timedelta(seconds=1),
            rid=older.rid,
        )
        await session.commit()
        loaded = await get_monitor(session, monitor.workspace_id, monitor.id)
        moment = _FROZEN + timedelta(seconds=30)
        still_open = await running_by_monitor(
            session, monitor.workspace_id, [loaded], moment
        )
        assert still_open[monitor.id] is True

        await record_ping(
            session,
            monitor.ping_token,
            PingKind.SUCCESS,
            _FROZEN + timedelta(seconds=2),
            rid=latest.rid,
        )
        await session.commit()
        loaded = await get_monitor(session, monitor.workspace_id, monitor.id)
        closed = await running_by_monitor(session, monitor.workspace_id, [loaded], moment)
        assert closed[monitor.id] is False


async def test_running_rejects_a_naive_clock() -> None:
    async with session_factory() as session:
        with pytest.raises(ValueError, match="timezone-aware"):
            await running_by_monitor(session, uuid.uuid4(), [], datetime(2026, 4, 1, 12, 0))
