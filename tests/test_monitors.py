"""Monitor CRUD, pause, and resume."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from alertify.auth.service import signup
from alertify.config import settings
from alertify.db.models.delivery import Event
from alertify.db.models.monitoring import Incident, Monitor, Ping, Project
from alertify.db.session import session_factory
from alertify.monitors import create_monitor, pause_monitor, resume_monitor, update_monitor
from tests.conftest import _open_client

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_TWO_HOURS = {"type": "interval", "every": 2, "unit": "hours"}
_CRON = {"type": "cron", "expression": "0 9 * * 1-5", "timezone": "America/New_York"}
_WEEKDAY_DEADLINE = datetime(2026, 3, 16, 13, 5, tzinfo=UTC)
_FROZEN_NOW = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
_RESPONSE_KEYS = {
    "id",
    "name",
    "status",
    "project_id",
    "tags",
    "grace_period_seconds",
    "schedule",
    "ping_token",
    "ping_url",
    "next_expected_at",
    "last_ping_at",
    "created_at",
    "updated_at",
}


def _body(**overrides: object) -> dict[str, object]:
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
) -> dict[str, object]:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": name, "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    body = response.json()
    assert isinstance(body, dict)
    return body


async def _count(model: type) -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def _load(monitor_id: uuid.UUID) -> dict[str, object] | None:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        if monitor is None:
            return None
        return {
            "name": monitor.name,
            "status": monitor.status,
            "check_type": monitor.check_type,
            "project_id": monitor.project_id,
            "tags": list(monitor.tags),
            "schedule_type": monitor.schedule_type,
            "interval_seconds": monitor.interval_seconds,
            "cron_expression": monitor.cron_expression,
            "timezone": monitor.timezone,
            "grace_period_seconds": monitor.grace_period_seconds,
            "next_expected_at": monitor.next_expected_at,
            "last_ping_at": monitor.last_ping_at,
            "ping_token": monitor.ping_token,
        }


async def _events(monitor_id: uuid.UUID) -> list[dict[str, object]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Event)
                .where(Event.monitor_id == monitor_id)
                .order_by(Event.created_at, Event.id)
            )
        ).all()
        return [
            {
                "type": row.type,
                "payload": dict(row.payload),
                "processed_at": row.processed_at,
                "workspace_id": row.workspace_id,
            }
            for row in rows
        ]


async def _project(workspace_id: uuid.UUID, name: str) -> uuid.UUID:
    project_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(Project(id=project_id, workspace_id=workspace_id, name=name))
        await session.commit()
    return project_id


async def _set_created_at(monitor_id: uuid.UUID, when: datetime) -> None:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        monitor.created_at = when
        await session.commit()


def _ping_url(token: str) -> str:
    base = settings.ping_base_url
    if base.endswith("/"):
        base = base[:-1]
    return f"{base}/{token}"


def _assert_monitor_body(body: dict[str, object]) -> None:
    assert set(body) == _RESPONSE_KEYS
    assert isinstance(body["ping_token"], str)
    assert len(body["ping_token"]) >= 32
    assert body["ping_url"] == _ping_url(body["ping_token"])
    created = datetime.fromisoformat(str(body["created_at"]))
    updated = datetime.fromisoformat(str(body["updated_at"]))
    assert created.tzinfo is not None
    assert updated.tzinfo is not None


async def test_create_interval_monitor(client: AsyncClient) -> None:
    await _signup(client)
    first = await client.post(
        "/v1/monitors",
        json=_body(name="  Nightly backup  ", tags=["Prod", "Nightly-Job"]),
    )
    second = await client.post(
        "/v1/monitors",
        json=_body(name="Hourly", schedule=_TWO_HOURS, grace_period_seconds=0),
    )
    assert first.status_code == 201
    assert second.status_code == 201
    left = first.json()
    right = second.json()
    _assert_monitor_body(left)
    _assert_monitor_body(right)
    assert left["name"] == "Nightly backup"
    assert left["status"] == "new"
    assert left["next_expected_at"] is None
    assert left["last_ping_at"] is None
    assert left["project_id"] is None
    assert left["tags"] == ["prod", "nightly-job"]
    assert left["grace_period_seconds"] == 300
    assert left["schedule"] == {"type": "interval", "every": 30, "unit": "minutes"}
    assert right["schedule"] == {"type": "interval", "every": 2, "unit": "hours"}
    assert right["next_expected_at"] is None
    assert right["status"] == "new"
    assert left["ping_token"] != right["ping_token"]
    assert left["ping_url"].endswith(str(left["ping_token"]))

    for body in (left, right):
        stored = await _load(uuid.UUID(str(body["id"])))
        assert stored is not None
        assert stored["check_type"] == "heartbeat"
        assert stored["status"] == "new"
        assert await _events(uuid.UUID(str(body["id"]))) == []
    assert await _count(Event) == 0


async def test_create_cron_deadline_is_exact() -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "cron@example.com", _PASSWORD)
        monitor = await create_monitor(
            session,
            created.workspace.id,
            name="Weekday",
            grace_period_seconds=300,
            project_id=None,
            tags=[],
            schedule=_CRON,
            now=_FROZEN_NOW,
        )
        assert monitor.status == "new"
        assert monitor.check_type == "heartbeat"
        assert monitor.schedule_type == "cron"
        assert monitor.interval_seconds is None
        assert monitor.cron_expression == "0 9 * * 1-5"
        assert monitor.timezone == "America/New_York"
        assert monitor.next_expected_at == _WEEKDAY_DEADLINE
        event_count = await session.scalar(
            select(func.count()).select_from(Event).where(Event.monitor_id == monitor.id)
        )
        assert event_count == 0
        await session.rollback()


async def test_api_rejects_invalid_monitor_fields(client: AsyncClient) -> None:
    await _signup(client)
    assert await _count(Monitor) == 0
    cases = [
        ("every 0", _body(schedule={"type": "interval", "every": 0, "unit": "minutes"})),
        ("unit days", _body(schedule={"type": "interval", "every": 1, "unit": "days"})),
        ("cron minute 60", _body(schedule={"type": "cron", "expression": "60 * * * *", "timezone": "UTC"})),
        (
            "timezone mars",
            _body(schedule={"type": "cron", "expression": "0 9 * * 1-5", "timezone": "Mars/Phobos"}),
        ),
        ("grace -1", _body(grace_period_seconds=-1)),
        ("grace 604801", _body(grace_period_seconds=604801)),
        ("blank name", _body(name="   ")),
        ("empty name", _body(name="")),
        ("bad tag", _body(tags=["Bad Tag"])),
        ("eleven tags", _body(tags=[f"t{i}" for i in range(11)])),
        ("duplicate tags", _body(tags=["Prod", "prod"])),
    ]
    for label, payload in cases:
        response = await client.post("/v1/monitors", json=payload)
        assert response.status_code == 400, label
        assert response.json()["detail"]
        assert isinstance(response.json()["detail"], str)
    assert await _count(Monitor) == 0

    missing_schedule = await client.post(
        "/v1/monitors",
        json={"name": "Nightly backup", "grace_period_seconds": 300},
    )
    tags_as_string = await client.post("/v1/monitors", json=_body(tags="prod"))
    assert missing_schedule.status_code == 422
    assert tags_as_string.status_code == 422
    assert await _count(Monitor) == 0


async def test_project_must_be_in_the_workspace(client: AsyncClient) -> None:
    ada = await _signup(client)
    ada_workspace = uuid.UUID(str(ada["workspace"]["id"]))
    async with _open_client() as other:
        bea = await _signup(other, name="Bea", email="bea@example.com")
    bea_workspace = uuid.UUID(str(bea["workspace"]["id"]))
    foreign = await _project(bea_workspace, "Foreign")
    before = await _count(Monitor)

    for project_id in (foreign, uuid.uuid4()):
        response = await client.post("/v1/monitors", json=_body(project_id=str(project_id)))
        assert response.status_code == 404
        assert response.json() == {"detail": "Project not found"}
    assert await _count(Monitor) == before

    own = await _project(ada_workspace, "Own")
    created = await client.post(
        "/v1/monitors",
        json=_body(project_id=str(own), tags=["Prod", "Api"]),
    )
    assert created.status_code == 201
    body = created.json()
    assert body["project_id"] == str(own)
    assert body["tags"] == ["prod", "api"]
    stored = await _load(uuid.UUID(body["id"]))
    assert stored is not None
    assert stored["project_id"] == own
    assert stored["tags"] == ["prod", "api"]


async def test_list_is_workspace_scoped_and_filters(client: AsyncClient) -> None:
    ada = await _signup(client)
    workspace_id = uuid.UUID(str(ada["workspace"]["id"]))
    project_id = await _project(workspace_id, "Client")
    empty_project = await _project(workspace_id, "Empty")

    async with _open_client() as other:
        bea = await _signup(other, name="Bea", email="bea@example.com")
        foreign = await other.post(
            "/v1/monitors",
            json=_body(name="Foreign", tags=["prod"]),
        )
        assert foreign.status_code == 201
        foreign_id = foreign.json()["id"]

    created = []
    specs = [
        ("Old", {"project_id": str(project_id), "tags": ["Prod"]}, datetime(2026, 1, 1, tzinfo=UTC)),
        ("Mid", {"tags": ["Staging"]}, datetime(2026, 1, 2, tzinfo=UTC)),
        (
            "New",
            {"project_id": str(project_id), "tags": ["Prod", "Api"]},
            datetime(2026, 1, 3, tzinfo=UTC),
        ),
    ]
    for name, extra, when in specs:
        response = await client.post("/v1/monitors", json=_body(name=name, **extra))
        assert response.status_code == 201
        monitor_id = uuid.UUID(response.json()["id"])
        await _set_created_at(monitor_id, when)
        created.append(response.json()["id"])
    old_id, mid_id, new_id = created
    await _set_created_at(uuid.UUID(foreign_id), datetime(2026, 2, 1, tzinfo=UTC))

    listed = await client.get("/v1/monitors")
    assert listed.status_code == 200
    ids = [item["id"] for item in listed.json()]
    assert ids == [new_id, mid_id, old_id]
    assert foreign_id not in ids

    by_project = await client.get("/v1/monitors", params={"project_id": str(project_id)})
    assert by_project.status_code == 200
    assert [item["id"] for item in by_project.json()] == [new_id, old_id]

    by_tag = await client.get("/v1/monitors", params={"tag": "Prod"})
    assert by_tag.status_code == 200
    assert [item["id"] for item in by_tag.json()] == [new_id, old_id]

    staging = await client.get("/v1/monitors", params={"tag": "staging"})
    assert staging.status_code == 200
    assert [item["id"] for item in staging.json()] == [mid_id]

    empty = await client.get("/v1/monitors", params={"project_id": str(empty_project)})
    assert empty.status_code == 200
    assert empty.json() == []

    foreign_project = await _project(uuid.UUID(str(bea["workspace"]["id"])), "Bea project")
    missing_project = await client.get("/v1/monitors", params={"project_id": str(foreign_project)})
    assert missing_project.status_code == 404
    assert missing_project.json() == {"detail": "Project not found"}

    bad_tag = await client.get("/v1/monitors", params={"tag": "Bad Tag"})
    assert bad_tag.status_code == 400
    assert isinstance(bad_tag.json()["detail"], str)


async def test_other_workspace_monitor_is_not_found(client: AsyncClient) -> None:
    await _signup(client)
    async with _open_client() as other:
        await _signup(other, name="Bea", email="bea@example.com")
        created = await other.post("/v1/monitors", json=_body(name="Theirs"))
        assert created.status_code == 201
        monitor_id = created.json()["id"]

        for method, path, kwargs in (
            ("get", f"/v1/monitors/{monitor_id}", {}),
            ("patch", f"/v1/monitors/{monitor_id}", {"json": {"name": "Stolen"}}),
            ("delete", f"/v1/monitors/{monitor_id}", {}),
            ("post", f"/v1/monitors/{monitor_id}/pause", {}),
            ("post", f"/v1/monitors/{monitor_id}/resume", {}),
        ):
            response = await client.request(method, path, **kwargs)
            assert response.status_code == 404
            assert response.json() == {"detail": "Monitor not found"}

        still = await other.get(f"/v1/monitors/{monitor_id}")
        assert still.status_code == 200
        assert still.json()["name"] == "Theirs"


async def test_patch_name_schedule_and_project(client: AsyncClient) -> None:
    ada = await _signup(client)
    project_id = await _project(uuid.UUID(str(ada["workspace"]["id"])), "Client")
    created = await client.post(
        "/v1/monitors",
        json=_body(project_id=str(project_id), tags=["prod"]),
    )
    assert created.status_code == 201
    body = created.json()
    monitor_id = body["id"]
    sentinel = datetime(2031, 5, 5, 5, 5, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await session.get(Monitor, uuid.UUID(monitor_id))
        assert monitor is not None
        monitor.next_expected_at = sentinel
        await session.commit()

    renamed = await client.patch(f"/v1/monitors/{monitor_id}", json={"name": "  Renamed  "})
    assert renamed.status_code == 200
    renamed_body = renamed.json()
    assert renamed_body["name"] == "Renamed"
    assert renamed_body["schedule"] == body["schedule"]
    assert renamed_body["status"] == "new"
    assert renamed_body["project_id"] == str(project_id)
    assert renamed_body["tags"] == ["prod"]
    assert datetime.fromisoformat(renamed_body["next_expected_at"]) == sentinel

    cron = await client.patch(f"/v1/monitors/{monitor_id}", json={"schedule": _CRON})
    assert cron.status_code == 200
    cron_body = cron.json()
    assert cron_body["schedule"] == _CRON
    assert cron_body["status"] == "new"
    assert cron_body["project_id"] == str(project_id)
    assert datetime.fromisoformat(cron_body["next_expected_at"]) != sentinel
    stored = await _load(uuid.UUID(monitor_id))
    assert stored is not None
    assert stored["schedule_type"] == "cron"
    assert stored["interval_seconds"] is None
    assert stored["cron_expression"] == "0 9 * * 1-5"
    assert stored["timezone"] == "America/New_York"
    assert stored["next_expected_at"] is not None
    assert stored["status"] == "new"

    cleared = await client.patch(f"/v1/monitors/{monitor_id}", json={"project_id": None})
    assert cleared.status_code == 200
    assert cleared.json()["project_id"] is None
    assert cleared.json()["schedule"] == _CRON
    assert await _events(uuid.UUID(monitor_id)) == []


async def test_update_recomputes_deadlines_from_the_stored_origin() -> None:
    origin = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    async with session_factory() as session:
        created = await signup(session, "Ada", "deadline@example.com", _PASSWORD)
        monitor = await create_monitor(
            session,
            created.workspace.id,
            name="Interval",
            grace_period_seconds=0,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=_FROZEN_NOW,
        )
        monitor.last_ping_at = origin
        await session.flush()
        updated = await update_monitor(
            session,
            created.workspace.id,
            monitor.id,
            now=_FROZEN_NOW,
            grace_period_seconds=300,
        )
        assert updated.status == "new"
        assert updated.next_expected_at == datetime(2026, 1, 15, 10, 35, tzinfo=UTC)

        switched = await update_monitor(
            session,
            created.workspace.id,
            monitor.id,
            now=_FROZEN_NOW,
            schedule=_CRON,
        )
        assert switched.status == "new"
        assert switched.interval_seconds is None
        assert switched.cron_expression == "0 9 * * 1-5"
        assert switched.timezone == "America/New_York"
        assert switched.next_expected_at == _WEEKDAY_DEADLINE

        paused = await pause_monitor(
            session,
            created.workspace.id,
            monitor.id,
            now=_FROZEN_NOW,
        )
        assert paused.status == "paused"
        assert paused.next_expected_at is None
        still_paused = await update_monitor(
            session,
            created.workspace.id,
            monitor.id,
            now=_FROZEN_NOW,
            schedule=_TWO_HOURS,
        )
        assert still_paused.status == "paused"
        assert still_paused.next_expected_at is None
        assert still_paused.interval_seconds == 7200
        assert still_paused.cron_expression is None
        assert still_paused.timezone is None
        await session.rollback()


async def test_pause_from_new(client: AsyncClient) -> None:
    ada = await _signup(client)
    created = await client.post("/v1/monitors", json=_body())
    assert created.status_code == 201
    monitor_id = created.json()["id"]
    assert created.json()["next_expected_at"] is None

    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
    body = paused.json()
    assert body["status"] == "paused"
    assert body["next_expected_at"] is None
    events = await _events(uuid.UUID(monitor_id))
    assert len(events) == 1
    assert events[0]["type"] == "monitor.paused"
    assert events[0]["payload"] == {"from_status": "new"}
    assert events[0]["processed_at"] is not None
    assert events[0]["workspace_id"] == uuid.UUID(str(ada["workspace"]["id"]))

    again = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert again.status_code == 409
    assert again.json() == {"detail": "Monitor is already paused"}
    assert len(await _events(uuid.UUID(monitor_id))) == 1

    now = datetime(2026, 4, 1, 8, 0, tzinfo=UTC)
    async with session_factory() as session:
        owner = await signup(session, "Ada", "pause@example.com", _PASSWORD)
        monitor = await create_monitor(
            session,
            owner.workspace.id,
            name="Exact",
            grace_period_seconds=60,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=now,
        )
        paused_row = await pause_monitor(session, owner.workspace.id, monitor.id, now=now)
        assert paused_row.status == "paused"
        assert paused_row.next_expected_at is None
        event = await session.scalar(select(Event).where(Event.monitor_id == monitor.id))
        assert event is not None
        assert event.type == "monitor.paused"
        assert event.payload == {"from_status": "new"}
        assert event.processed_at == now
        await session.rollback()


async def test_resume_never_pinged_interval(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/monitors", json=_body())
    monitor_id = created.json()["id"]
    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200

    resumed = await client.post(f"/v1/monitors/{monitor_id}/resume")
    assert resumed.status_code == 200
    body = resumed.json()
    assert body["status"] == "new"
    assert body["next_expected_at"] is None
    events = await _events(uuid.UUID(monitor_id))
    assert [event["type"] for event in events] == ["monitor.paused", "monitor.resumed"]
    resumed_event = events[1]
    assert resumed_event["payload"] == {"to_status": "new"}
    assert resumed_event["processed_at"] is not None

    again = await client.post(f"/v1/monitors/{monitor_id}/resume")
    assert again.status_code == 409
    assert again.json() == {"detail": "Monitor is not paused"}
    assert [event["type"] for event in await _events(uuid.UUID(monitor_id))] == [
        "monitor.paused",
        "monitor.resumed",
    ]


async def test_resume_never_pinged_cron(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/monitors", json=_body(schedule=_CRON))
    assert created.status_code == 201
    monitor_id = created.json()["id"]
    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"
    assert paused.json()["next_expected_at"] is None

    resumed = await client.post(f"/v1/monitors/{monitor_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "new"
    assert resumed.json()["next_expected_at"] is not None
    assert resumed.json()["schedule"] == _CRON

    async with session_factory() as session:
        owner = await signup(session, "Ada", "resume-cron@example.com", _PASSWORD)
        monitor = await create_monitor(
            session,
            owner.workspace.id,
            name="Weekday",
            grace_period_seconds=300,
            project_id=None,
            tags=[],
            schedule=_CRON,
            now=_FROZEN_NOW,
        )
        await pause_monitor(session, owner.workspace.id, monitor.id, now=_FROZEN_NOW)
        row = await resume_monitor(session, owner.workspace.id, monitor.id, now=_FROZEN_NOW)
        assert row.status == "new"
        assert row.last_ping_at is None
        assert row.next_expected_at == _WEEKDAY_DEADLINE
        event = await session.scalar(
            select(Event).where(
                Event.monitor_id == monitor.id,
                Event.type == "monitor.resumed",
            )
        )
        assert event is not None
        assert event.payload == {"to_status": "new"}
        assert event.processed_at == _FROZEN_NOW
        await session.rollback()


async def test_resume_paused_interval_uses_a_fresh_window() -> None:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    old_ping = datetime(2020, 1, 1, tzinfo=UTC)
    async with session_factory() as session:
        owner = await signup(session, "Ada", "fresh@example.com", _PASSWORD)
        monitor = await create_monitor(
            session,
            owner.workspace.id,
            name="Interval",
            grace_period_seconds=60,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=now,
        )
        await pause_monitor(session, owner.workspace.id, monitor.id, now=now)
        monitor.last_ping_at = old_ping
        await session.flush()
        resumed = await resume_monitor(session, owner.workspace.id, monitor.id, now=now)
        assert resumed.status == "up"
        assert resumed.next_expected_at == datetime(2026, 6, 1, 12, 31, tzinfo=UTC)
        assert resumed.next_expected_at is not None
        assert resumed.next_expected_at > now
        assert resumed.next_expected_at != datetime(2020, 1, 1, 0, 31, tzinfo=UTC)
        await session.rollback()


async def test_resume_with_open_incident_is_down(client: AsyncClient) -> None:
    ada = await _signup(client)
    workspace_id = uuid.UUID(str(ada["workspace"]["id"]))
    created = await client.post("/v1/monitors", json=_body())
    assert created.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    ping_at = datetime(2026, 2, 1, 9, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        monitor.last_ping_at = ping_at
        session.add(
            Incident(
                workspace_id=workspace_id,
                monitor_id=monitor_id,
                started_at=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
            )
        )
        await session.commit()

    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
    resumed = await client.post(f"/v1/monitors/{monitor_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "down"
    assert resumed.json()["next_expected_at"] is None
    events = await _events(monitor_id)
    assert events[-1]["type"] == "monitor.resumed"
    assert events[-1]["payload"] == {"to_status": "down"}
    assert events[-1]["processed_at"] is not None


async def test_delete_removes_the_monitor_and_its_events(client: AsyncClient) -> None:
    ada = await _signup(client)
    workspace_id = uuid.UUID(str(ada["workspace"]["id"]))
    created = await client.post("/v1/monitors", json=_body())
    monitor_id = uuid.UUID(created.json()["id"])
    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
    assert await _events(monitor_id)

    async with session_factory() as session:
        session.add(
            Ping(
                workspace_id=workspace_id,
                monitor_id=monitor_id,
                received_at=datetime(2026, 2, 1, tzinfo=UTC),
            )
        )
        session.add(
            Incident(
                workspace_id=workspace_id,
                monitor_id=monitor_id,
                started_at=datetime(2026, 2, 1, tzinfo=UTC),
            )
        )
        await session.commit()

    deleted = await client.delete(f"/v1/monitors/{monitor_id}")
    assert deleted.status_code == 204
    assert deleted.content == b""
    missing = await client.get(f"/v1/monitors/{monitor_id}")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "Monitor not found"}
    assert await _load(monitor_id) is None
    assert await _events(monitor_id) == []
    async with session_factory() as session:
        pings = await session.scalar(
            select(func.count()).select_from(Ping).where(Ping.monitor_id == monitor_id)
        )
        incidents = await session.scalar(
            select(func.count()).select_from(Incident).where(Incident.monitor_id == monitor_id)
        )
    assert pings == 0
    assert incidents == 0


async def test_missing_cookie_is_unauthorized() -> None:
    async with _open_client() as anonymous:
        listed = await anonymous.get("/v1/monitors")
        created = await anonymous.post("/v1/monitors", json=_body())
    assert listed.status_code == 401
    assert listed.json() == {"detail": "Not authenticated"}
    assert created.status_code == 401
    assert created.json() == {"detail": "Not authenticated"}
    assert await _count(Monitor) == 0


async def test_ping_token_collision_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    issued = iter(["a" * 43, "a" * 43, "b" * 43])

    def token_urlsafe(nbytes: int) -> str:
        assert nbytes == 32
        return next(issued)

    monkeypatch.setattr("alertify.monitors.service.secrets.token_urlsafe", token_urlsafe)
    async with session_factory() as session:
        owner = await signup(session, "Ada", "tokens@example.com", _PASSWORD)
        kwargs: dict[str, object] = {
            "name": "One",
            "grace_period_seconds": 0,
            "project_id": None,
            "tags": [],
            "schedule": _INTERVAL,
            "now": datetime(2026, 1, 1, tzinfo=UTC),
        }
        first = await create_monitor(session, owner.workspace.id, **kwargs)  # type: ignore[arg-type]
        second = await create_monitor(
            session,
            owner.workspace.id,
            **{**kwargs, "name": "Two"},  # type: ignore[arg-type]
        )
        assert first.ping_token == "a" * 43
        assert second.ping_token == "b" * 43
        await session.commit()
    assert await _count(Monitor) == 2
