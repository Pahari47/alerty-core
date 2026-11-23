"""Monitor CRUD, clone, pause, resume, and dashboard test ping."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from urllib.parse import urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from alertify.auth.service import signup
from alertify.config import settings
from alertify.db.models.delivery import Channel, Event
from alertify.db.models.enums import PingKind
from alertify.db.models.monitoring import Incident, Monitor, Ping
from alertify.db.session import session_factory
from alertify.monitors import create_monitor, pause_monitor, resume_monitor, update_monitor
from alertify.pings import PingRateLimiter, record_ping
from services.ingest.main import app as ingest_app
from tests.conftest import _open_client, confirm_signup
from tests.test_plan_limits import _changed_plan

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_TWO_HOURS = {"type": "interval", "every": 2, "unit": "hours"}
_CRON = {"type": "cron", "expression": "0 9 * * 1-5", "timezone": "America/New_York"}
_SLACK = {"webhook_url": "https://hooks.slack.com/services/T00/B00/secret"}
_WEBHOOK = {"url": "https://ops.example.com/hooks/alertify"}
_WEEKDAY_DEADLINE = datetime(2026, 3, 16, 13, 5, tzinfo=UTC)
_FROZEN_NOW = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
_RESPONSE_KEYS = {
    "id",
    "name",
    "status",
    "running",
    "project_id",
    "project_name",
    "tags",
    "grace_period_seconds",
    "schedule",
    "ping_token",
    "ping_url",
    "slug",
    "slug_ping_url",
    "next_expected_at",
    "last_ping_at",
    "created_at",
    "updated_at",
    "channels_customized",
    "channel_ids",
    "group_ids",
    "alert_channels",
    "only_post",
    "description",
    "keyword_filtering",
    "failure_keywords",
    "success_keywords",
    "start_keywords",
    "keyword_no_match",
    "badge_token",
    "badge_url",
    "tag_badges",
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
    return await confirm_signup(client, email)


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
            "only_post": monitor.only_post,
            "description": monitor.description,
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


async def _stored_pings(monitor_id: uuid.UUID) -> list[dict[str, object]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Ping)
                .where(Ping.monitor_id == monitor_id)
                .order_by(Ping.received_at, Ping.id)
            )
        ).all()
        return [
            {
                "kind": row.kind,
                "body": row.body,
                "rid": row.rid,
                "exit_code": row.exit_code,
                "workspace_id": row.workspace_id,
            }
            for row in rows
        ]


async def _project(workspace_id: uuid.UUID, name: str) -> uuid.UUID:
    from alertify.projects import create_project

    async with session_factory() as session:
        project = await create_project(session, workspace_id, name)
        project_id = project.id
        await session.commit()
    return project_id


async def _set_created_at(monitor_id: uuid.UUID, when: datetime) -> None:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        monitor.created_at = when
        await session.commit()


async def _set_channel_created_at(channel_id: uuid.UUID, when: datetime) -> None:
    async with session_factory() as session:
        channel = await session.get(Channel, channel_id)
        assert channel is not None
        channel.created_at = when
        await session.commit()


def _join_url(base: str, token: str) -> str:
    if base.endswith("/"):
        base = base[:-1]
    return f"{base}/{token}"


def _ping_url(token: str) -> str:
    return _join_url(settings.ping_base_url, token)


def _badge_url(token: str) -> str:
    return _join_url(settings.badge_base_url, token)


def _assert_monitor_body(body: dict[str, object]) -> None:
    assert set(body) == _RESPONSE_KEYS
    assert isinstance(body["running"], bool)
    assert body["project_name"] is None or isinstance(body["project_name"], str)
    if body["project_id"] is None:
        assert body["project_name"] is None
    alert_channels = body["alert_channels"]
    assert isinstance(alert_channels, list)
    for channel in alert_channels:
        assert set(channel) == {"id", "name", "type", "enabled"}
        assert isinstance(channel["enabled"], bool)
    assert isinstance(body["only_post"], bool)
    assert body["description"] is None or isinstance(body["description"], str)
    assert isinstance(body["keyword_filtering"], bool)
    assert isinstance(body["failure_keywords"], str)
    assert isinstance(body["success_keywords"], str)
    assert isinstance(body["start_keywords"], str)
    assert body["keyword_no_match"] in {"failure", "ignore"}
    assert isinstance(body["ping_token"], str)
    assert len(body["ping_token"]) >= 32
    assert body["ping_url"] == _ping_url(str(body["ping_token"]))
    assert body["slug"] is None or isinstance(body["slug"], str)
    if body["slug"] is None:
        assert body["slug_ping_url"] is None
    elif body["slug_ping_url"] is not None:
        assert isinstance(body["slug_ping_url"], str)
        assert str(body["slug_ping_url"]).endswith("/" + str(body["slug"]))
    assert isinstance(body["badge_token"], str)
    assert len(str(body["badge_token"])) >= 32
    assert body["badge_token"] != body["ping_token"]
    assert body["badge_token"] != body["id"]
    assert body["badge_url"] == _badge_url(str(body["badge_token"]))
    assert "?" not in str(body["badge_url"])
    tag_badges = body["tag_badges"]
    assert isinstance(tag_badges, list)
    assert [item["tag"] for item in tag_badges] == body["tags"]
    for item in tag_badges:
        assert set(item) == {"tag", "badge_url"}
        url = str(item["badge_url"])
        token = url.rsplit("/", 1)[-1]
        assert len(token) >= 32
        assert token != body["ping_token"]
        assert url == _badge_url(token)
        assert "?" not in url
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
    assert left["running"] is False
    assert right["running"] is False
    assert left["next_expected_at"] is None
    assert left["last_ping_at"] is None
    assert left["project_id"] == right["project_id"]
    assert isinstance(left["project_id"], str)
    assert left["project_name"] == "Default"
    assert right["project_name"] == "Default"
    account_channels = (await client.get("/v1/channels")).json()
    assert [row["name"] for row in account_channels] == ["Email"]
    signup_email = {
        "id": account_channels[0]["id"],
        "name": "Email",
        "type": "email",
        "enabled": True,
    }
    assert left["alert_channels"] == [signup_email]
    assert right["alert_channels"] == [signup_email]
    assert left["tags"] == ["prod", "nightly-job"]
    assert left["grace_period_seconds"] == 300
    assert left["schedule"] == {"type": "interval", "every": 30, "unit": "minutes"}
    assert left["channels_customized"] is False
    assert left["channel_ids"] == []
    assert left["group_ids"] == []
    assert right["schedule"] == {"type": "interval", "every": 2, "unit": "hours"}
    assert right["channels_customized"] is False
    assert right["channel_ids"] == []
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
            ("post", f"/v1/monitors/{monitor_id}/clone", {}),
            ("post", f"/v1/monitors/{monitor_id}/pause", {}),
            ("post", f"/v1/monitors/{monitor_id}/resume", {}),
            ("post", f"/v1/monitors/{monitor_id}/test", {}),
            ("put", f"/v1/monitors/{monitor_id}/channels", {"json": {"channel_ids": []}}),
        ):
            response = await client.request(method, path, **kwargs)
            assert response.status_code == 404
            assert response.json() == {"detail": "Monitor not found"}

        still = await other.get(f"/v1/monitors/{monitor_id}")
        assert still.status_code == 200
        assert still.json()["name"] == "Theirs"
    assert await _count(Monitor) == 1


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
    assert cleared.status_code == 400
    assert cleared.json() == {"detail": "A monitor must belong to a project"}
    kept = await client.get(f"/v1/monitors/{monitor_id}")
    assert kept.json()["project_id"] == str(project_id)
    assert kept.json()["schedule"] == _CRON
    assert kept.json()["ping_token"] == body["ping_token"]
    other = await client.post("/v1/projects", json={"name": "Moved"})
    assert other.status_code == 201
    moved = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"project_id": other.json()["id"]},
    )
    assert moved.status_code == 200
    assert moved.json()["project_id"] == other.json()["id"]
    assert moved.json()["ping_token"] == body["ping_token"]
    assert moved.json()["ping_url"] == body["ping_url"]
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
        cloned = await anonymous.post(f"/v1/monitors/{uuid.uuid4()}/clone")
        replaced = await anonymous.put(
            f"/v1/monitors/{uuid.uuid4()}/channels",
            json={"channel_ids": []},
        )
    assert listed.status_code == 401
    assert listed.json() == {"detail": "Not authenticated"}
    assert created.status_code == 401
    assert created.json() == {"detail": "Not authenticated"}
    assert cloned.status_code == 401
    assert cloned.json() == {"detail": "Not authenticated"}
    assert replaced.status_code == 401
    assert replaced.json() == {"detail": "Not authenticated"}
    assert await _count(Monitor) == 0


async def test_ping_token_collision_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    # Default project badge, first ping, its badge, the colliding ping,
    # the retried ping, then the second badge.
    issued = iter(["p" * 43, "a" * 43, "c" * 43, "a" * 43, "b" * 43, "d" * 43])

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


def _channel_body(name: str, config: dict[str, str], *, channel_type: str = "slack") -> dict[str, object]:
    return {"name": name, "type": channel_type, "config": config}


async def test_replace_channels_returns_the_monitor(client: AsyncClient) -> None:
    await _signup(client)
    ignored = await client.post(
        "/v1/monitors",
        json=_body(channels_customized=True, channel_ids=[str(uuid.uuid4())]),
    )
    assert ignored.status_code == 201
    ignored_body = ignored.json()
    _assert_monitor_body(ignored_body)
    assert ignored_body["channels_customized"] is False
    assert ignored_body["channel_ids"] == []
    assert ignored_body["status"] == "new"
    monitor_id = ignored_body["id"]
    plain = await client.post("/v1/monitors", json=_body(name="Plain"))
    assert plain.status_code == 201
    plain_id = plain.json()["id"]

    later = await client.post("/v1/channels", json=_channel_body("Later", _SLACK))
    earlier = await client.post(
        "/v1/channels",
        json=_channel_body("Earlier", _WEBHOOK, channel_type="webhook"),
    )
    assert later.status_code == 201
    assert earlier.status_code == 201
    later_id = later.json()["id"]
    earlier_id = earlier.json()["id"]
    await _set_channel_created_at(uuid.UUID(later_id), datetime(2026, 2, 1, tzinfo=UTC))
    await _set_channel_created_at(uuid.UUID(earlier_id), datetime(2026, 1, 1, tzinfo=UTC))
    disabled = await client.patch(f"/v1/channels/{earlier_id}", json={"enabled": False})
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False

    replaced = await client.put(
        f"/v1/monitors/{monitor_id}/channels",
        json={"channel_ids": [later_id, earlier_id]},
    )
    assert replaced.status_code == 200
    body = replaced.json()
    _assert_monitor_body(body)
    assert body["id"] == monitor_id
    assert body["name"] == "Nightly backup"
    assert body["status"] == "new"
    assert body["channels_customized"] is True
    assert body["channel_ids"] == [earlier_id, later_id]
    assert body["ping_token"] == ignored_body["ping_token"]
    assert await _events(uuid.UUID(monitor_id)) == []

    fetched = await client.get(f"/v1/monitors/{monitor_id}")
    assert fetched.status_code == 200
    assert fetched.json()["channels_customized"] is True
    assert fetched.json()["channel_ids"] == [earlier_id, later_id]

    listed = await client.get("/v1/monitors")
    assert listed.status_code == 200
    by_id = {item["id"]: item for item in listed.json()}
    assert by_id[monitor_id]["channels_customized"] is True
    assert by_id[monitor_id]["channel_ids"] == [earlier_id, later_id]
    assert by_id[plain_id]["channels_customized"] is False
    assert by_id[plain_id]["channel_ids"] == []

    renamed = await client.patch(f"/v1/monitors/{monitor_id}", json={"name": "Renamed"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Renamed"
    assert renamed.json()["status"] == "new"
    assert renamed.json()["channels_customized"] is True
    assert renamed.json()["channel_ids"] == [earlier_id, later_id]

    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"
    assert paused.json()["channel_ids"] == [earlier_id, later_id]
    resumed = await client.post(f"/v1/monitors/{monitor_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "new"
    assert resumed.json()["channels_customized"] is True
    assert resumed.json()["channel_ids"] == [earlier_id, later_id]

    channels = await client.get("/v1/channels")
    assert channels.status_code == 200
    stored = {item["id"]: item for item in channels.json()}
    assert stored[earlier_id]["enabled"] is False
    assert stored[earlier_id]["config"] == _WEBHOOK
    assert stored[later_id]["enabled"] is True
    assert stored[later_id]["config"] == _SLACK
    assert stored[later_id]["name"] == "Later"


async def test_empty_channel_list_is_stored(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/monitors", json=_body())
    assert created.status_code == 201
    monitor_id = created.json()["id"]
    channel = await client.post("/v1/channels", json=_channel_body("Slack", _SLACK))
    assert channel.status_code == 201
    channel_id = channel.json()["id"]

    selected = await client.put(
        f"/v1/monitors/{monitor_id}/channels",
        json={"channel_ids": [channel_id]},
    )
    assert selected.status_code == 200
    assert selected.json()["channel_ids"] == [channel_id]

    cleared = await client.put(
        f"/v1/monitors/{monitor_id}/channels",
        json={"channel_ids": []},
    )
    assert cleared.status_code == 200
    body = cleared.json()
    _assert_monitor_body(body)
    assert body["channels_customized"] is True
    assert body["channel_ids"] == []
    assert body["status"] == "new"
    assert await _events(uuid.UUID(monitor_id)) == []

    fetched = await client.get(f"/v1/monitors/{monitor_id}")
    assert fetched.json()["channels_customized"] is True
    assert fetched.json()["channel_ids"] == []
    still = await client.get("/v1/channels")
    assert [item["name"] for item in still.json()] == ["Slack", "Email"]
    assert still.json()[0]["id"] == channel_id
    assert still.json()[0]["enabled"] is True
    assert still.json()[0]["config"] == _SLACK
    assert still.json()[1]["config"] == {"to": "ada@example.com"}
    assert still.json()[1]["enabled"] is True


async def test_bad_channel_ids_leave_the_set_unchanged(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/monitors", json=_body())
    monitor_id = created.json()["id"]
    own = await client.post("/v1/channels", json=_channel_body("Own", _SLACK))
    assert own.status_code == 201
    own_id = own.json()["id"]
    selected = await client.put(
        f"/v1/monitors/{monitor_id}/channels",
        json={"channel_ids": [own_id]},
    )
    assert selected.status_code == 200

    async with _open_client() as other:
        await _signup(other, name="Bea", email="bea-channels@example.com")
        foreign = await other.post("/v1/channels", json=_channel_body("Foreign", _WEBHOOK, channel_type="webhook"))
        assert foreign.status_code == 201
        foreign_id = foreign.json()["id"]

    cases = [
        ({"channel_ids": [own_id, own_id]}, "Channel ids must be unique."),
        ({"channel_ids": [foreign_id]}, "Channel is not in this workspace."),
        ({"channel_ids": [str(uuid.uuid4())]}, "Channel is not in this workspace."),
        ({"channel_ids": [own_id, foreign_id]}, "Channel is not in this workspace."),
    ]
    for payload, detail in cases:
        response = await client.put(f"/v1/monitors/{monitor_id}/channels", json=payload)
        assert response.status_code == 400
        assert response.json() == {"detail": detail}
        fetched = await client.get(f"/v1/monitors/{monitor_id}")
        assert fetched.json()["channels_customized"] is True
        assert fetched.json()["channel_ids"] == [own_id]
        assert fetched.json()["status"] == "new"

    for payload in (
        {},
        {"channel_ids": "nope"},
        {"channel_ids": ["not-a-uuid"]},
        {"channel_ids": None},
    ):
        response = await client.put(f"/v1/monitors/{monitor_id}/channels", json=payload)
        assert response.status_code == 422
        fetched = await client.get(f"/v1/monitors/{monitor_id}")
        assert fetched.json()["channel_ids"] == [own_id]
    assert await _events(uuid.UUID(monitor_id)) == []
    listed = await client.get("/v1/channels")
    assert [item["name"] for item in listed.json()] == ["Own", "Email"]
    assert listed.json()[0]["id"] == own_id


async def test_replace_channels_for_another_workspace_is_not_found(client: AsyncClient) -> None:
    await _signup(client)
    own = await client.post("/v1/channels", json=_channel_body("Own", _SLACK))
    assert own.status_code == 201
    own_id = own.json()["id"]
    async with _open_client() as other:
        await _signup(other, name="Bea", email="bea-monitor@example.com")
        created = await other.post("/v1/monitors", json=_body(name="Theirs"))
        assert created.status_code == 201
        monitor_id = created.json()["id"]
        assert created.json()["channels_customized"] is False
        assert created.json()["channel_ids"] == []

        missing = await client.put(
            f"/v1/monitors/{monitor_id}/channels",
            json={"channel_ids": [own_id]},
        )
        unknown = await client.put(
            f"/v1/monitors/{uuid.uuid4()}/channels",
            json={"channel_ids": []},
        )
        assert missing.status_code == 404
        assert missing.json() == {"detail": "Monitor not found"}
        assert unknown.status_code == 404
        assert unknown.json() == {"detail": "Monitor not found"}

        still = await other.get(f"/v1/monitors/{monitor_id}")
        assert still.status_code == 200
        assert still.json()["name"] == "Theirs"
        assert still.json()["channels_customized"] is False
        assert still.json()["channel_ids"] == []


async def test_only_post_defaults_true_and_patch_toggles_it(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/monitors", json=_body())
    assert created.status_code == 201
    body = created.json()
    _assert_monitor_body(body)
    assert body["only_post"] is True
    monitor_id = body["id"]
    stored = await _load(uuid.UUID(monitor_id))
    assert stored is not None
    assert stored["only_post"] is True

    listed = await client.get("/v1/monitors")
    assert listed.status_code == 200
    assert listed.json()[0]["only_post"] is True
    fetched = await client.get(f"/v1/monitors/{monitor_id}")
    assert fetched.status_code == 200
    assert fetched.json()["only_post"] is True

    omitted = await client.patch(f"/v1/monitors/{monitor_id}", json={"name": "Renamed"})
    assert omitted.status_code == 200
    assert omitted.json()["name"] == "Renamed"
    assert omitted.json()["only_post"] is True
    renamed = await _load(uuid.UUID(monitor_id))
    assert renamed is not None
    assert renamed["only_post"] is True

    enabled = await client.post("/v1/monitors", json=_body(name="Strict", only_post=True))
    assert enabled.status_code == 201
    enabled_body = enabled.json()
    _assert_monitor_body(enabled_body)
    assert enabled_body["only_post"] is True
    strict_id = enabled_body["id"]
    strict = await _load(uuid.UUID(strict_id))
    assert strict is not None
    assert strict["only_post"] is True

    explicit_false = await client.post("/v1/monitors", json=_body(name="Open", only_post=False))
    assert explicit_false.status_code == 201
    assert explicit_false.json()["only_post"] is False

    before = await _count(Monitor)
    null_create = await client.post("/v1/monitors", json=_body(name="Null", only_post=None))
    null_patch = await client.patch(f"/v1/monitors/{monitor_id}", json={"only_post": None})
    assert null_create.status_code == 422
    assert null_patch.status_code == 422
    assert await _count(Monitor) == before
    untouched = await _load(uuid.UUID(monitor_id))
    assert untouched is not None
    assert untouched["only_post"] is True

    turned_on = await client.patch(f"/v1/monitors/{monitor_id}", json={"only_post": True})
    assert turned_on.status_code == 200
    assert turned_on.json()["only_post"] is True
    assert turned_on.json()["name"] == "Renamed"
    left = await client.patch(f"/v1/monitors/{monitor_id}", json={"grace_period_seconds": 300})
    assert left.status_code == 200
    assert left.json()["only_post"] is True
    assert left.json()["grace_period_seconds"] == 300
    kept = await _load(uuid.UUID(monitor_id))
    assert kept is not None
    assert kept["only_post"] is True

    turned_off = await client.patch(f"/v1/monitors/{monitor_id}", json={"only_post": False})
    assert turned_off.status_code == 200
    assert turned_off.json()["only_post"] is False

    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"
    assert paused.json()["only_post"] is False
    resumed = await client.post(f"/v1/monitors/{monitor_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "new"
    assert resumed.json()["only_post"] is False

    await client.patch(f"/v1/monitors/{strict_id}", json={"only_post": True})
    channel = await client.post("/v1/channels", json=_channel_body("Slack", _SLACK))
    assert channel.status_code == 201
    replaced = await client.put(
        f"/v1/monitors/{strict_id}/channels",
        json={"channel_ids": [channel.json()["id"]]},
    )
    assert replaced.status_code == 200
    _assert_monitor_body(replaced.json())
    assert replaced.json()["only_post"] is True
    assert replaced.json()["channels_customized"] is True

    again = await client.get("/v1/monitors")
    by_id = {item["id"]: item["only_post"] for item in again.json()}
    assert by_id[monitor_id] is False
    assert by_id[strict_id] is True
    assert by_id[explicit_false.json()["id"]] is False


_RUNBOOK = "Nightly backup of the client database"


async def test_description_is_optional_and_patch_sets_or_clears_it(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _signup(client)
    with caplog.at_level(logging.DEBUG):
        created = await client.post(
            "/v1/monitors",
            json=_body(description=f"  {_RUNBOOK}  "),
        )
        omitted = await client.post("/v1/monitors", json=_body(name="Plain"))
        blank = await client.post("/v1/monitors", json=_body(name="Blank", description=" \n\t "))
        explicit_null = await client.post(
            "/v1/monitors",
            json=_body(name="Null", description=None),
        )
        long_blank = await client.post(
            "/v1/monitors",
            json=_body(name="Spaces", description=" " * 2001),
        )
    assert created.status_code == 201
    body = created.json()
    _assert_monitor_body(body)
    assert body["description"] == _RUNBOOK
    monitor_id = body["id"]
    stored = await _load(uuid.UUID(monitor_id))
    assert stored is not None
    assert stored["description"] == _RUNBOOK
    assert _RUNBOOK not in caplog.text

    assert omitted.status_code == 201
    assert omitted.json()["description"] is None
    assert blank.status_code == 201
    assert blank.json()["description"] is None
    assert explicit_null.status_code == 201
    assert explicit_null.json()["description"] is None
    assert long_blank.status_code == 201
    assert long_blank.json()["description"] is None
    for response in (omitted, blank, explicit_null, long_blank):
        row = await _load(uuid.UUID(response.json()["id"]))
        assert row is not None
        assert row["description"] is None

    listed = await client.get("/v1/monitors")
    assert listed.status_code == 200
    by_id = {item["id"]: item["description"] for item in listed.json()}
    assert by_id[monitor_id] == _RUNBOOK
    assert by_id[omitted.json()["id"]] is None
    fetched = await client.get(f"/v1/monitors/{monitor_id}")
    assert fetched.status_code == 200
    _assert_monitor_body(fetched.json())
    assert fetched.json()["description"] == _RUNBOOK

    renamed = await client.patch(f"/v1/monitors/{monitor_id}", json={"name": "Renamed"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Renamed"
    assert renamed.json()["description"] == _RUNBOOK
    kept = await _load(uuid.UUID(monitor_id))
    assert kept is not None
    assert kept["description"] == _RUNBOOK

    padded = "x" * 2000
    exact = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"description": f"  {padded}  "},
    )
    assert exact.status_code == 200
    assert exact.json()["description"] == padded

    before = await _count(Monitor)
    too_long = "y" * 2001
    rejected_create = await client.post("/v1/monitors", json=_body(name="Long", description=too_long))
    rejected_patch = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"description": too_long},
    )
    rejected_type = await client.patch(f"/v1/monitors/{monitor_id}", json={"description": 12})
    assert rejected_create.status_code == 422
    assert rejected_patch.status_code == 422
    assert rejected_type.status_code == 422
    assert await _count(Monitor) == before
    assert too_long not in caplog.text
    unchanged = await _load(uuid.UUID(monitor_id))
    assert unchanged is not None
    assert unchanged["description"] == padded

    cleared_blank = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"description": "   "},
    )
    assert cleared_blank.status_code == 200
    assert cleared_blank.json()["description"] is None
    assert cleared_blank.json()["name"] == "Renamed"
    blank_row = await _load(uuid.UUID(monitor_id))
    assert blank_row is not None
    assert blank_row["description"] is None

    restored = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"description": _RUNBOOK},
    )
    assert restored.status_code == 200
    cleared_null = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"description": None},
    )
    assert cleared_null.status_code == 200
    assert cleared_null.json()["description"] is None
    null_row = await _load(uuid.UUID(monitor_id))
    assert null_row is not None
    assert null_row["description"] is None

    await client.patch(f"/v1/monitors/{monitor_id}", json={"description": _RUNBOOK})
    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
    _assert_monitor_body(paused.json())
    assert paused.json()["description"] == _RUNBOOK
    resumed = await client.post(f"/v1/monitors/{monitor_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["description"] == _RUNBOOK
    events = await _events(uuid.UUID(monitor_id))
    assert [event["type"] for event in events] == ["monitor.paused", "monitor.resumed"]
    assert all("description" not in event["payload"] for event in events)
    assert _RUNBOOK not in caplog.text

    channel = await client.post("/v1/channels", json=_channel_body("Slack", _SLACK))
    assert channel.status_code == 201
    replaced = await client.put(
        f"/v1/monitors/{monitor_id}/channels",
        json={"channel_ids": [channel.json()["id"]]},
    )
    assert replaced.status_code == 200
    _assert_monitor_body(replaced.json())
    assert replaced.json()["description"] == _RUNBOOK
    assert replaced.json()["channels_customized"] is True


def _slug_ping_url(ping_key: str, slug: str) -> str:
    return f"{_ping_url(ping_key)}/{slug}"


async def test_slug_is_unique_locked_and_needs_a_workspace_key(client: AsyncClient) -> None:
    await _signup(client)
    projects = await client.get("/v1/projects")
    assert projects.status_code == 200
    default_id = next(row["id"] for row in projects.json() if row["name"] == "Default")
    other = await client.post("/v1/projects", json={"name": "Ops"})
    assert other.status_code == 201
    other_id = other.json()["id"]

    missing_project = await client.post(
        "/v1/monitors",
        content=json.dumps(_body(name="Loose")),
        headers={"content-type": "application/json"},
    )
    assert missing_project.status_code == 400
    assert missing_project.json() == {"detail": "A monitor must belong to a project"}
    explicit_null = await client.post("/v1/monitors", json=_body(name="Loose", project_id=None))
    assert explicit_null.status_code == 400
    assert explicit_null.json() == {"detail": "A monitor must belong to a project"}

    named = await client.post(
        "/v1/monitors",
        json=_body(name="Backup", project_id=default_id, slug="database-backup"),
    )
    assert named.status_code == 201
    body = named.json()
    _assert_monitor_body(body)
    assert body["slug"] == "database-backup"
    assert body["slug_ping_url"] is None
    monitor_id = body["id"]
    ping_token = body["ping_token"]
    ping_url = body["ping_url"]

    duplicate = await client.post(
        "/v1/monitors",
        json=_body(name="Other", project_id=other_id, slug="database-backup"),
    )
    assert duplicate.status_code == 409
    assert duplicate.json() == {"detail": "Slug already exists"}
    assert isinstance(duplicate.json()["detail"], str)

    long_slug = "a" * 100
    long = await client.post(
        "/v1/monitors",
        json=_body(name="Long", project_id=other_id, slug=long_slug),
    )
    assert long.status_code == 201
    assert long.json()["slug"] == long_slug
    assert long.json()["slug_ping_url"] is None

    before = await _count(Monitor)
    for illegal in ("Bad", "has space", "a" * 101, "foo.bar", ""):
        rejected = await client.post(
            "/v1/monitors",
            json=_body(name="Illegal", project_id=default_id, slug=illegal),
        )
        patched = await client.patch(f"/v1/monitors/{monitor_id}", json={"slug": illegal})
        assert rejected.status_code == 422
        assert patched.status_code == 422
    assert await _count(Monitor) == before

    kept = await client.patch(f"/v1/monitors/{monitor_id}", json={"name": "Renamed"})
    assert kept.status_code == 200
    assert kept.json()["slug"] == "database-backup"
    assert kept.json()["name"] == "Renamed"
    same = await client.patch(f"/v1/monitors/{monitor_id}", json={"slug": "database-backup"})
    assert same.status_code == 200
    assert same.json()["slug"] == "database-backup"
    locked = await client.patch(f"/v1/monitors/{monitor_id}", json={"slug": None})
    assert locked.status_code == 400
    assert locked.json() == {"detail": "Slug cannot be changed"}
    changed = await client.patch(f"/v1/monitors/{monitor_id}", json={"slug": "nightly_job"})
    assert changed.status_code == 400
    assert changed.json() == {"detail": "Slug cannot be changed"}
    still = await client.get(f"/v1/monitors/{monitor_id}")
    assert still.json()["slug"] == "database-backup"

    plain = await client.post("/v1/monitors", json=_body(name="Plain", project_id=other_id))
    assert plain.status_code == 201
    assert plain.json()["slug"] is None
    null_slug = await client.patch(f"/v1/monitors/{plain.json()['id']}", json={"slug": None})
    assert null_slug.status_code == 200
    assert null_slug.json()["slug"] is None
    assert null_slug.json()["slug_ping_url"] is None

    moved = await client.patch(f"/v1/monitors/{monitor_id}", json={"project_id": other_id})
    assert moved.status_code == 200
    assert moved.json()["project_id"] == other_id
    assert moved.json()["slug"] == "database-backup"
    assert moved.json()["ping_token"] == ping_token
    assert moved.json()["ping_url"] == ping_url
    assert moved.json()["slug_ping_url"] is None

    generated = await client.post("/v1/workspace/ping-key")
    assert generated.status_code == 201
    key = generated.json()["ping_key"]
    assert isinstance(key, str) and len(key) >= 32
    fetched = await client.get(f"/v1/monitors/{monitor_id}")
    assert fetched.json()["slug"] == "database-backup"
    assert fetched.json()["slug_ping_url"] == _slug_ping_url(key, "database-backup")
    by_token = await client.get(f"/v1/monitors/{ping_token}")
    assert by_token.status_code == 200
    assert by_token.json()["id"] == monitor_id
    assert by_token.json()["ping_url"] == ping_url
    missing = await client.get("/v1/monitors/not-a-monitor")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "Monitor not found"}
    patched_token = await client.patch(f"/v1/monitors/{ping_token}", json={"name": "Nope"})
    assert patched_token.status_code == 422


async def test_keyword_fields_default_and_patch_only_what_was_sent(client: AsyncClient) -> None:
    await _signup(client, email="keywords@example.com")
    created = await client.post("/v1/monitors", json=_body())
    assert created.status_code == 201
    body = created.json()
    _assert_monitor_body(body)
    assert body["keyword_filtering"] is False
    assert body["failure_keywords"] == ""
    assert body["success_keywords"] == ""
    assert body["start_keywords"] == ""
    assert body["keyword_no_match"] == "failure"
    monitor_id = body["id"]

    listed = await client.get("/v1/monitors")
    assert listed.status_code == 200
    assert listed.json()[0]["keyword_filtering"] is False
    assert listed.json()[0]["keyword_no_match"] == "failure"
    fetched = await client.get(f"/v1/monitors/{monitor_id}")
    assert fetched.status_code == 200
    assert fetched.json()["failure_keywords"] == ""

    renamed = await client.patch(f"/v1/monitors/{monitor_id}", json={"name": "Renamed"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Renamed"
    assert renamed.json()["keyword_filtering"] is False
    assert renamed.json()["failure_keywords"] == ""
    assert renamed.json()["keyword_no_match"] == "failure"

    one_list = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"failure_keywords": "disk full"},
    )
    assert one_list.status_code == 200
    assert one_list.json()["failure_keywords"] == "disk full"
    assert one_list.json()["success_keywords"] == ""
    assert one_list.json()["start_keywords"] == ""
    assert one_list.json()["keyword_filtering"] is False
    assert one_list.json()["keyword_no_match"] == "failure"
    assert one_list.json()["name"] == "Renamed"

    exact = "a" * 2000
    turned_on = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={
            "keyword_filtering": True,
            "success_keywords": " Backup successful ",
            "start_keywords": exact,
            "keyword_no_match": "ignore",
        },
    )
    assert turned_on.status_code == 200
    assert turned_on.json()["keyword_filtering"] is True
    assert turned_on.json()["failure_keywords"] == "disk full"
    assert turned_on.json()["success_keywords"] == " Backup successful "
    assert turned_on.json()["start_keywords"] == exact
    assert turned_on.json()["keyword_no_match"] == "ignore"

    explicit = await client.post(
        "/v1/monitors",
        json=_body(
            name="Filtered",
            keyword_filtering=True,
            failure_keywords="disk full",
            success_keywords="Backup successful",
            start_keywords="run started",
            keyword_no_match="ignore",
        ),
    )
    assert explicit.status_code == 201
    explicit_body = explicit.json()
    _assert_monitor_body(explicit_body)
    assert explicit_body["keyword_filtering"] is True
    assert explicit_body["failure_keywords"] == "disk full"
    assert explicit_body["success_keywords"] == "Backup successful"
    assert explicit_body["start_keywords"] == "run started"
    assert explicit_body["keyword_no_match"] == "ignore"

    before = await _count(Monitor)
    bad_bool = await client.post(
        "/v1/monitors",
        json=_body(name="Bad", keyword_filtering="yes"),
    )
    bad_null = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"keyword_filtering": None},
    )
    bad_number = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"keyword_filtering": 1},
    )
    too_long = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"success_keywords": "b" * 2001},
    )
    too_long_create = await client.post(
        "/v1/monitors",
        json=_body(name="Long", failure_keywords="c" * 2001),
    )
    bad_match = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"keyword_no_match": "skip"},
    )
    null_match = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"keyword_no_match": None},
    )
    null_list = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"failure_keywords": None},
    )
    assert bad_bool.status_code == 422
    assert bad_null.status_code == 422
    assert bad_number.status_code == 422
    assert too_long.status_code == 422
    assert too_long_create.status_code == 422
    assert bad_match.status_code == 422
    assert null_match.status_code == 422
    assert null_list.status_code == 422
    assert await _count(Monitor) == before

    kept = (await client.get(f"/v1/monitors/{monitor_id}")).json()
    assert kept["keyword_filtering"] is True
    assert kept["failure_keywords"] == "disk full"
    assert kept["success_keywords"] == " Backup successful "
    assert kept["start_keywords"] == exact
    assert kept["keyword_no_match"] == "ignore"

    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
    assert paused.json()["keyword_filtering"] is True
    assert paused.json()["keyword_no_match"] == "ignore"
    resumed = await client.post(f"/v1/monitors/{monitor_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["start_keywords"] == exact
    assert resumed.json()["failure_keywords"] == "disk full"


@pytest.fixture
async def ingest() -> AsyncIterator[AsyncClient]:
    ingest_app.state.limiter = PingRateLimiter()
    ingest_app.state.ip_limiter = PingRateLimiter(per_minute=1_000_000, burst=1_000_000)
    ingest_app.state.process_limiter = PingRateLimiter(per_minute=1_000_000, burst=1_000_000)
    transport = ASGITransport(app=ingest_app)
    async with AsyncClient(transport=transport, base_url="http://ingest") as ingest_client:
        yield ingest_client


async def test_clone_copies_a_cron_monitor_and_leaves_the_original(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, email="clone-cron@example.com")
    generated = await client.post("/v1/workspace/ping-key")
    assert generated.status_code == 201
    project = await client.post("/v1/projects", json={"name": "Ops"})
    assert project.status_code == 201
    project_id = project.json()["id"]
    created = await client.post(
        "/v1/monitors",
        json=_body(
            name="Nightly backup",
            project_id=project_id,
            tags=["db", "nightly"],
            schedule=_CRON,
            grace_period_seconds=420,
            only_post=True,
            description="Restart the backup worker.",
            slug="nightly-backup",
            keyword_filtering=True,
            failure_keywords="disk full",
            success_keywords="backup ok",
            start_keywords="starting",
            keyword_no_match="ignore",
        ),
    )
    assert created.status_code == 201
    source_id = created.json()["id"]
    assert created.json()["slug"] == "nightly-backup"
    assert isinstance(created.json()["slug_ping_url"], str)

    channel = await client.post("/v1/channels", json=_channel_body("Slack", _SLACK))
    assert channel.status_code == 201
    channel_id = channel.json()["id"]
    disabled = await client.patch(f"/v1/channels/{channel_id}", json={"enabled": False})
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    replaced = await client.put(
        f"/v1/monitors/{source_id}/channels",
        json={"channel_ids": [channel_id]},
    )
    assert replaced.status_code == 200
    before = (await client.get(f"/v1/monitors/{source_id}")).json()
    assert before["channels_customized"] is True
    assert before["channel_ids"] == [channel_id]
    assert before["only_post"] is True
    assert before["description"] == "Restart the backup worker."
    assert before["keyword_filtering"] is True

    cloned = await client.post(f"/v1/monitors/{source_id}/clone")
    assert cloned.status_code == 201
    body = cloned.json()
    _assert_monitor_body(body)
    assert body["name"] == "Copy of Nightly backup"
    assert body["schedule"] == _CRON
    assert body["grace_period_seconds"] == 420
    assert body["tags"] == ["db", "nightly"]
    assert body["only_post"] is True
    assert body["description"] == "Restart the backup worker."
    assert body["keyword_filtering"] is True
    assert body["failure_keywords"] == "disk full"
    assert body["success_keywords"] == "backup ok"
    assert body["start_keywords"] == "starting"
    assert body["keyword_no_match"] == "ignore"
    assert body["project_id"] == project_id
    assert body["channel_ids"] == [channel_id]
    assert body["channels_customized"] is True
    assert body["status"] == "new"
    assert body["running"] is False
    assert body["last_ping_at"] is None
    assert body["id"] != source_id
    assert body["ping_token"] != before["ping_token"]
    assert body["ping_url"] != before["ping_url"]
    assert body["badge_token"] != before["badge_token"]
    assert body["slug"] is None
    assert body["slug_ping_url"] is None
    clone_id = body["id"]
    slugged = await client.post(
        f"/v1/monitors/{source_id}/clone",
        json={"slug": "copy-of-nightly"},
    )
    assert slugged.status_code == 201
    assert slugged.json()["slug"] == "copy-of-nightly"
    assert slugged.json()["slug_ping_url"] == _slug_ping_url(
        str(generated.json()["ping_key"]),
        "copy-of-nightly",
    )
    assert slugged.json()["project_id"] == project_id
    assert slugged.json()["ping_token"] not in {before["ping_token"], body["ping_token"]}
    assert slugged.json()["name"] == "Copy of Nightly backup"
    empty_slug = await client.post(f"/v1/monitors/{source_id}/clone", json={"slug": None})
    assert empty_slug.status_code == 201
    assert empty_slug.json()["slug"] is None
    taken = await client.post(
        f"/v1/monitors/{source_id}/clone",
        json={"slug": "copy-of-nightly"},
    )
    assert taken.status_code == 409
    assert taken.json() == {"detail": "Slug already exists"}
    bad_slug = await client.post(f"/v1/monitors/{source_id}/clone", json={"slug": "Not Legal"})
    assert bad_slug.status_code == 422
    assert (await client.get(f"/v1/monitors/{source_id}")).json()["slug"] == "nightly-backup"
    assert await _events(uuid.UUID(clone_id)) == []

    assert (await client.get(f"/v1/monitors/{clone_id}/pings")).json() == []
    incidents = await client.get(f"/v1/monitors/{clone_id}/incidents")
    assert incidents.status_code == 200
    assert incidents.json()["incidents"] == []
    assert (await client.get(f"/v1/monitors/{source_id}")).json() == before
    listed_channels = await client.get("/v1/channels")
    assert listed_channels.status_code == 200
    stored_channel = next(item for item in listed_channels.json() if item["id"] == channel_id)
    assert stored_channel["enabled"] is False

    clone_path = urlparse(str(body["ping_url"])).path
    assert clone_path.endswith("/" + str(body["ping_token"]))
    posted = await ingest.post(clone_path, content=b"backup ok")
    assert posted.status_code == 200
    assert posted.text == "ok\n"
    clone_pings = await client.get(f"/v1/monitors/{clone_id}/pings")
    assert clone_pings.status_code == 200
    assert [row["kind"] for row in clone_pings.json()] == ["success"]
    assert (await client.get(f"/v1/monitors/{source_id}/pings")).json() == []
    assert (await client.get(f"/v1/monitors/{source_id}/incidents")).json()["incidents"] == []
    assert (await client.get(f"/v1/monitors/{source_id}")).json() == before
    after_ping = await client.get(f"/v1/monitors/{clone_id}")
    assert after_ping.json()["status"] == "up"
    assert after_ping.json()["ping_token"] == body["ping_token"]


async def test_clone_without_a_custom_channel_set(client: AsyncClient) -> None:
    await _signup(client, email="clone-plain@example.com")
    created = await client.post("/v1/monitors", json=_body(name="Plain"))
    assert created.status_code == 201
    original = created.json()
    assert original["channels_customized"] is False
    assert original["channel_ids"] == []
    assert original["description"] is None

    cloned = await client.post(f"/v1/monitors/{original['id']}/clone")
    assert cloned.status_code == 201
    body = cloned.json()
    _assert_monitor_body(body)
    assert body["name"] == "Copy of Plain"
    assert body["channels_customized"] is False
    assert body["channel_ids"] == []
    assert body["group_ids"] == []
    assert body["description"] is None
    assert body["status"] == "new"
    assert body["running"] is False
    assert body["id"] != original["id"]
    assert body["ping_token"] != original["ping_token"]
    assert body["slug"] is None

    again = await client.post(f"/v1/monitors/{original['id']}/clone")
    assert again.status_code == 201
    assert again.json()["name"] == "Copy of Plain"
    assert again.json()["id"] not in {body["id"], original["id"]}
    assert again.json()["channels_customized"] is False
    assert again.json()["channel_ids"] == []
    assert await _count(Monitor) == 3

    fetched = await client.get(f"/v1/monitors/{original['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["name"] == "Plain"
    assert fetched.json()["ping_token"] == original["ping_token"]
    assert fetched.json()["channels_customized"] is False
    assert fetched.json()["channel_ids"] == []


async def test_clone_copies_an_empty_channel_set(client: AsyncClient) -> None:
    await _signup(client, email="clone-empty@example.com")
    created = await client.post("/v1/monitors", json=_body(name="Empty set"))
    assert created.status_code == 201
    source_id = created.json()["id"]
    cleared = await client.put(
        f"/v1/monitors/{source_id}/channels",
        json={"channel_ids": []},
    )
    assert cleared.status_code == 200
    assert cleared.json()["channels_customized"] is True
    assert cleared.json()["channel_ids"] == []

    cloned = await client.post(f"/v1/monitors/{source_id}/clone")
    assert cloned.status_code == 201
    body = cloned.json()
    assert body["name"] == "Copy of Empty set"
    assert body["channels_customized"] is True
    assert body["channel_ids"] == []
    assert body["status"] == "new"
    original = await client.get(f"/v1/monitors/{source_id}")
    assert original.json()["name"] == "Empty set"
    assert original.json()["channels_customized"] is True
    assert original.json()["channel_ids"] == []
    assert original.json()["ping_token"] == created.json()["ping_token"]


async def test_clone_name_stays_within_200_characters(client: AsyncClient) -> None:
    await _signup(client, email="clone-name@example.com")
    original_name = "n" * 200
    created = await client.post("/v1/monitors", json=_body(name=original_name))
    assert created.status_code == 201
    assert created.json()["name"] == original_name
    cloned = await client.post(f"/v1/monitors/{created.json()['id']}/clone")
    assert cloned.status_code == 201
    name = cloned.json()["name"]
    assert name == "Copy of " + ("n" * 192)
    assert len(name) == 200
    assert name.startswith("Copy of ")
    fetched = await client.get(f"/v1/monitors/{created.json()['id']}")
    assert fetched.json()["name"] == original_name
    assert fetched.json()["ping_token"] == created.json()["ping_token"]


async def test_clone_at_the_monitor_cap_creates_nothing(client: AsyncClient) -> None:
    await _signup(client, email="clone-cap@example.com")
    async with _changed_plan(max_monitors=1):
        created = await client.post("/v1/monitors", json=_body(name="Only"))
        assert created.status_code == 201
        before = created.json()
        assert await _count(Monitor) == 1
        rejected = await client.post(f"/v1/monitors/{before['id']}/clone")
        assert rejected.status_code == 400
        assert rejected.json() == {"detail": "Plan monitor limit is 1."}
        assert isinstance(rejected.json()["detail"], str)
        assert await _count(Monitor) == 1
        fetched = await client.get(f"/v1/monitors/{before['id']}")
        assert fetched.status_code == 200
        assert fetched.json() == before


async def test_clone_unknown_monitor_is_not_found(client: AsyncClient) -> None:
    await _signup(client, email="clone-missing@example.com")
    created = await client.post("/v1/monitors", json=_body(name="Keep"))
    assert created.status_code == 201
    before = created.json()
    missing = await client.post(f"/v1/monitors/{uuid.uuid4()}/clone")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "Monitor not found"}
    assert await _count(Monitor) == 1
    fetched = await client.get(f"/v1/monitors/{before['id']}")
    assert fetched.status_code == 200
    assert fetched.json() == before


_READ_ONLY = "This API key is read-only."
_TEST_PING_BODY = "Alerty test ping."
_FILTERED = {
    "keyword_filtering": True,
    "failure_keywords": "disk full",
    "success_keywords": "Backup successful",
    "start_keywords": "run started",
}


async def test_test_ping_marks_a_new_monitor_up(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ada = await _signup(client, email="test-ping-up@example.com")
    created = await client.post("/v1/monitors", json=_body(name="Nightly backup"))
    assert created.status_code == 201
    created_body = created.json()
    monitor_id = uuid.UUID(created_body["id"])
    assert created_body["status"] == "new"
    assert created_body["last_ping_at"] is None
    assert await _count(Ping) == 0

    with caplog.at_level(logging.DEBUG):
        tested = await client.post(f"/v1/monitors/{monitor_id}/test")
    assert tested.status_code == 200
    body = tested.json()
    _assert_monitor_body(body)
    assert body["id"] == str(monitor_id)
    assert body["status"] == "up"
    assert body["running"] is False
    assert body["last_ping_at"] is not None
    assert body["next_expected_at"] is not None
    assert body["ping_token"] == created_body["ping_token"]
    assert body["ping_url"] == created_body["ping_url"]
    assert created_body["ping_token"] not in caplog.text
    assert body["ping_url"] not in caplog.text
    assert _TEST_PING_BODY not in caplog.text

    pings = await _stored_pings(monitor_id)
    assert len(pings) == 1
    assert pings[0]["kind"] == "success"
    assert pings[0]["body"] == _TEST_PING_BODY
    assert pings[0]["rid"] is None
    assert pings[0]["exit_code"] is None
    assert pings[0]["workspace_id"] == uuid.UUID(str(ada["workspace"]["id"]))
    listed = await client.get(f"/v1/monitors/{monitor_id}/pings")
    assert listed.status_code == 200
    assert listed.json()[0]["kind"] == "success"
    assert listed.json()[0]["body"] == _TEST_PING_BODY
    assert listed.json()[0]["exit_code"] is None
    events = await _events(monitor_id)
    assert [event["type"] for event in events] == ["ping.received"]
    assert events[0]["processed_at"] is not None


async def test_test_ping_records_when_only_post_is_true(client: AsyncClient) -> None:
    await _signup(client, email="test-ping-post@example.com")
    created = await client.post("/v1/monitors", json=_body(name="Strict", only_post=True))
    assert created.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    assert created.json()["only_post"] is True

    tested = await client.post(f"/v1/monitors/{monitor_id}/test")
    assert tested.status_code == 200
    body = tested.json()
    _assert_monitor_body(body)
    assert body["only_post"] is True
    assert body["status"] == "up"
    assert body["last_ping_at"] is not None
    pings = await _stored_pings(monitor_id)
    assert len(pings) == 1
    assert pings[0]["kind"] == "success"
    assert pings[0]["body"] == _TEST_PING_BODY


async def test_test_ping_leaves_a_paused_monitor_paused(client: AsyncClient) -> None:
    await _signup(client, email="test-ping-paused@example.com")
    created = await client.post("/v1/monitors", json=_body(name="Paused"))
    assert created.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"
    assert paused.json()["last_ping_at"] is None
    assert paused.json()["next_expected_at"] is None

    tested = await client.post(f"/v1/monitors/{monitor_id}/test")
    assert tested.status_code == 200
    body = tested.json()
    _assert_monitor_body(body)
    assert body["status"] == "paused"
    assert body["last_ping_at"] is not None
    assert body["next_expected_at"] is None
    assert body["running"] is False
    pings = await _stored_pings(monitor_id)
    assert len(pings) == 1
    assert pings[0]["kind"] == "success"
    assert pings[0]["body"] == _TEST_PING_BODY
    assert [event["type"] for event in await _events(monitor_id)] == ["monitor.paused"]


async def test_test_ping_recovers_a_down_monitor(client: AsyncClient) -> None:
    await _signup(client, email="test-ping-recover@example.com")
    created = await client.post("/v1/monitors", json=_body(name="Down"))
    assert created.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    failed_at = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        await record_ping(session, monitor.ping_token, PingKind.FAIL, failed_at)
        await session.commit()
    down = await client.get(f"/v1/monitors/{monitor_id}")
    assert down.status_code == 200
    assert down.json()["status"] == "down"

    tested = await client.post(f"/v1/monitors/{monitor_id}/test")
    assert tested.status_code == 200
    body = tested.json()
    _assert_monitor_body(body)
    assert body["status"] == "up"
    assert body["last_ping_at"] is not None
    assert body["ping_url"] == created.json()["ping_url"]
    history = await client.get(f"/v1/monitors/{monitor_id}/incidents")
    assert history.status_code == 200
    incidents = history.json()["incidents"]
    assert len(incidents) == 1
    assert incidents[0]["resolved_at"] is not None
    events = await _events(monitor_id)
    assert [event["type"] for event in events] == ["monitor.down", "monitor.recovered"]
    assert events[1]["payload"] == {"from_status": "down", "body": _TEST_PING_BODY}
    assert events[1]["processed_at"] is None
    pings = await _stored_pings(monitor_id)
    assert [row["kind"] for row in pings] == ["fail", "success"]
    assert pings[1]["body"] == _TEST_PING_BODY
    assert pings[1]["rid"] is None
    assert pings[1]["exit_code"] is None


async def test_test_ping_keyword_no_match_failure_stays_success(client: AsyncClient) -> None:
    await _signup(client, email="test-ping-fail@example.com")
    created = await client.post(
        "/v1/monitors",
        json=_body(name="Filtered", **_FILTERED, keyword_no_match="failure"),
    )
    assert created.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    assert created.json()["status"] == "new"
    assert created.json()["last_ping_at"] is None
    assert created.json()["keyword_filtering"] is True
    assert created.json()["keyword_no_match"] == "failure"

    tested = await client.post(f"/v1/monitors/{monitor_id}/test")
    assert tested.status_code == 200
    body = tested.json()
    assert body["status"] == "up"
    assert body["last_ping_at"] is not None
    assert body["next_expected_at"] is not None
    pings = await _stored_pings(monitor_id)
    assert len(pings) == 1
    assert pings[0]["kind"] == "success"
    assert pings[0]["body"] == _TEST_PING_BODY
    history = await client.get(f"/v1/monitors/{monitor_id}/incidents")
    assert history.json()["incidents"] == []
    assert [event["type"] for event in await _events(monitor_id)] == ["ping.received"]


async def test_test_ping_keyword_no_match_ignore_stays_success(client: AsyncClient) -> None:
    await _signup(client, email="test-ping-ignore@example.com")
    created = await client.post(
        "/v1/monitors",
        json=_body(name="Quiet", **_FILTERED, keyword_no_match="ignore"),
    )
    assert created.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    before = created.json()
    assert before["status"] == "new"
    assert before["last_ping_at"] is None
    assert before["keyword_filtering"] is True
    assert before["keyword_no_match"] == "ignore"

    tested = await client.post(f"/v1/monitors/{monitor_id}/test")
    assert tested.status_code == 200
    body = tested.json()
    assert body["status"] == "up"
    assert body["last_ping_at"] is not None
    assert body["next_expected_at"] is not None
    assert body["last_ping_at"] != before["last_ping_at"]
    pings = await _stored_pings(monitor_id)
    assert len(pings) == 1
    assert pings[0]["kind"] == "success"
    assert pings[0]["body"] == _TEST_PING_BODY
    history = await client.get(f"/v1/monitors/{monitor_id}/incidents")
    assert history.json()["incidents"] == []
    assert [event["type"] for event in await _events(monitor_id)] == ["ping.received"]


async def test_test_ping_other_workspace_stores_nothing(client: AsyncClient) -> None:
    await _signup(client, email="test-ping-ada@example.com")
    async with _open_client() as other:
        await _signup(other, name="Bea", email="test-ping-bea@example.com")
        created = await other.post("/v1/monitors", json=_body(name="Theirs"))
        assert created.status_code == 201
        monitor_id = created.json()["id"]
        assert await _count(Ping) == 0

        missing = await client.post(f"/v1/monitors/{monitor_id}/test")
        assert missing.status_code == 404
        assert missing.json() == {"detail": "Monitor not found"}
        assert await _count(Ping) == 0

        still = await other.get(f"/v1/monitors/{monitor_id}")
        assert still.status_code == 200
        assert still.json()["status"] == "new"
        assert still.json()["last_ping_at"] is None
        assert still.json()["name"] == "Theirs"


async def test_test_ping_read_only_key_stores_nothing(client: AsyncClient) -> None:
    await _signup(client, email="test-ping-read@example.com")
    created = await client.post("/v1/monitors", json=_body(name="Keep"))
    assert created.status_code == 201
    monitor_id = created.json()["id"]
    key = await client.post("/v1/api-keys", json={"name": "Reader", "access": "read"})
    assert key.status_code == 201
    headers = {"Authorization": f"Bearer {key.json()['key']}"}
    assert await _count(Ping) == 0

    async with _open_client() as bearer:
        rejected = await bearer.post(f"/v1/monitors/{monitor_id}/test", headers=headers)
    assert rejected.status_code == 403
    assert rejected.json() == {"detail": _READ_ONLY}
    assert isinstance(rejected.json()["detail"], str)
    assert await _count(Ping) == 0

    still = await client.get(f"/v1/monitors/{monitor_id}")
    assert still.status_code == 200
    assert still.json()["status"] == "new"
    assert still.json()["last_ping_at"] is None
    assert still.json()["ping_url"] == created.json()["ping_url"]


def _alert_channel(
    channel_id: str,
    name: str,
    channel_type: str,
    *,
    enabled: bool,
) -> dict[str, object]:
    return {
        "id": channel_id,
        "name": name,
        "type": channel_type,
        "enabled": enabled,
    }


async def _workspace_of(monitor_id: str) -> uuid.UUID:
    async with session_factory() as session:
        monitor = await session.get(Monitor, uuid.UUID(monitor_id))
        assert monitor is not None
        return monitor.workspace_id


async def _clear_project(monitor_id: str) -> None:
    async with session_factory() as session:
        monitor = await session.get(Monitor, uuid.UUID(monitor_id))
        assert monitor is not None
        monitor.project_id = None
        await session.commit()


async def _insert_channel(
    workspace_id: uuid.UUID,
    *,
    name: str,
    channel_type: str,
    config: dict[str, str],
    enabled: bool,
    created_at: datetime,
) -> str:
    async with session_factory() as session:
        channel = Channel(
            workspace_id=workspace_id,
            name=name,
            type=channel_type,
            config=config,
            enabled=enabled,
        )
        session.add(channel)
        await session.flush()
        channel_id = channel.id
        await session.commit()
    await _set_channel_created_at(channel_id, created_at)
    return str(channel_id)


async def test_list_adds_project_name_and_the_table_channel_set(client: AsyncClient) -> None:
    await _signup(client, email="monitor-table@example.com")
    ops = await client.post("/v1/projects", json={"name": "Ops"})
    billing = await client.post("/v1/projects", json={"name": "Billing"})
    assert ops.status_code == 201
    assert billing.status_code == 201
    ops_id = ops.json()["id"]
    billing_id = billing.json()["id"]

    created = {
        name: await client.post(
            "/v1/monitors",
            json=_body(name=name, project_id=ops_id if name != "Billing job" else billing_id),
        )
        for name in ("Ops job", "Billing job", "Grouped job", "Empty group", "Loose job")
    }
    assert [response.status_code for response in created.values()] == [201, 201, 201, 201, 201]
    ids = {name: response.json()["id"] for name, response in created.items()}
    await _clear_project(ids["Loose job"])
    workspace_id = await _workspace_of(ids["Ops job"])

    mail = await _insert_channel(
        workspace_id,
        name="Mail",
        channel_type="email",
        config={"to": "ada@example.com", "project_id": billing_id},
        enabled=True,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    quiet = await _insert_channel(
        workspace_id,
        name="Quiet",
        channel_type="slack",
        config=_SLACK,
        enabled=False,
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    legacy_token = "123456:legacy-secret-token"
    legacy = await _insert_channel(
        workspace_id,
        name="Legacy",
        channel_type="telegram",
        config={"bot_token": legacy_token, "chat_id": "42"},
        enabled=True,
        created_at=datetime(2026, 1, 3, tzinfo=UTC),
    )
    blank = await _insert_channel(
        workspace_id,
        name="Blank",
        channel_type="telegram",
        config={"chat_id": "43", "project_id": "   "},
        enabled=True,
        created_at=datetime(2026, 1, 4, tzinfo=UTC),
    )
    billing_chat = await _insert_channel(
        workspace_id,
        name="Billing chat",
        channel_type="telegram",
        config={"chat_id": "44", "project_id": billing_id},
        enabled=True,
        created_at=datetime(2026, 1, 5, tzinfo=UTC),
    )
    ops_chat = await _insert_channel(
        workspace_id,
        name="Ops chat",
        channel_type="telegram",
        config={"chat_id": "45", "project_id": ops_id},
        enabled=True,
        created_at=datetime(2026, 1, 6, tzinfo=UTC),
    )
    async with _open_client() as other:
        await _signup(other, name="Bea", email="monitor-table-bea@example.com")
        foreign = await other.post("/v1/channels", json=_channel_body("Foreign", _WEBHOOK, channel_type="webhook"))
        assert foreign.status_code == 201
        foreign_id = foreign.json()["id"]

    shared = [
        _alert_channel(mail, "Mail", "email", enabled=True),
        _alert_channel(legacy, "Legacy", "telegram", enabled=True),
        _alert_channel(blank, "Blank", "telegram", enabled=True),
    ]
    quiet_row = _alert_channel(quiet, "Quiet", "slack", enabled=False)
    ops_chat_row = _alert_channel(ops_chat, "Ops chat", "telegram", enabled=True)
    billing_row = _alert_channel(billing_chat, "Billing chat", "telegram", enabled=True)
    account_email = next(
        row["id"] for row in (await client.get("/v1/channels")).json() if row["name"] == "Email"
    )
    email_row = _alert_channel(account_email, "Email", "email", enabled=True)
    ops_default = [*shared, ops_chat_row, email_row]
    billing_default = [*shared, billing_row, email_row]
    loose_default = [*shared, email_row]

    listed = await client.get("/v1/monitors")
    assert listed.status_code == 200
    by_name = {row["name"]: row for row in listed.json()}
    assert by_name["Ops job"]["project_id"] == ops_id
    assert by_name["Ops job"]["project_name"] == "Ops"
    assert by_name["Ops job"]["alert_channels"] == ops_default
    assert by_name["Billing job"]["project_name"] == "Billing"
    assert by_name["Billing job"]["alert_channels"] == billing_default
    assert by_name["Grouped job"]["alert_channels"] == ops_default
    assert by_name["Empty group"]["alert_channels"] == ops_default
    assert by_name["Loose job"]["project_id"] is None
    assert by_name["Loose job"]["project_name"] is None
    assert by_name["Loose job"]["alert_channels"] == loose_default
    dumped = json.dumps([row["alert_channels"] for row in listed.json()])
    assert legacy_token not in dumped
    assert _SLACK["webhook_url"] not in dumped
    assert "ada@example.com" not in dumped
    assert "config" not in dumped
    assert foreign_id not in dumped
    one = await client.get(f"/v1/monitors/{ids['Ops job']}")
    assert one.status_code == 200
    assert one.json()["project_name"] == "Ops"
    assert one.json()["alert_channels"] == ops_default

    replaced = await client.put(
        f"/v1/monitors/{ids['Billing job']}/channels",
        json={"channel_ids": [ops_chat, quiet]},
    )
    assert replaced.status_code == 200
    assert replaced.json()["channels_customized"] is True
    assert replaced.json()["alert_channels"] == [quiet_row, ops_chat_row]

    holder = await client.post(
        "/v1/channel-groups",
        json={"name": "holder", "channel_ids": [mail]},
    )
    assert holder.status_code == 201
    holder_id = holder.json()["id"]
    emptied = await client.patch(f"/v1/channel-groups/{holder_id}", json={"channel_ids": []})
    assert emptied.status_code == 200
    assert emptied.json()["channel_ids"] == []
    bundle = await client.post(
        "/v1/channel-groups",
        json={"name": "bundle", "channel_ids": [quiet, billing_chat]},
    )
    assert bundle.status_code == 201
    stored = await client.put(
        f"/v1/monitors/{ids['Grouped job']}/channels",
        json={"channel_ids": [quiet]},
    )
    assert stored.status_code == 200
    attached = await client.put(
        f"/v1/monitors/{ids['Grouped job']}/groups",
        json={"group_ids": [bundle.json()["id"], holder_id]},
    )
    assert attached.status_code == 200
    assert attached.json()["alert_channels"] == [quiet_row, billing_row]
    empty = await client.put(
        f"/v1/monitors/{ids['Empty group']}/groups",
        json={"group_ids": [holder_id]},
    )
    assert empty.status_code == 200
    assert empty.json()["channels_customized"] is True
    assert empty.json()["channel_ids"] == []
    assert empty.json()["alert_channels"] == []

    renamed = await client.patch(f"/v1/projects/{ops_id}", json={"name": "Ops West"})
    assert renamed.status_code == 200
    again = await client.get("/v1/monitors")
    assert again.status_code == 200
    after = {row["name"]: row for row in again.json()}
    assert after["Ops job"]["project_name"] == "Ops West"
    assert after["Ops job"]["alert_channels"] == ops_default
    assert after["Billing job"]["project_name"] == "Billing"
    assert after["Billing job"]["alert_channels"] == [quiet_row, ops_chat_row]
    assert after["Grouped job"]["project_name"] == "Ops West"
    assert after["Grouped job"]["alert_channels"] == [quiet_row, billing_row]
    assert after["Empty group"]["project_name"] == "Ops West"
    assert after["Empty group"]["alert_channels"] == []
    assert after["Loose job"]["project_name"] is None
    assert after["Loose job"]["alert_channels"] == loose_default
    fetched = await client.get(f"/v1/monitors/{ids['Grouped job']}")
    assert fetched.json()["project_name"] == after["Grouped job"]["project_name"]
    assert fetched.json()["alert_channels"] == after["Grouped job"]["alert_channels"]
