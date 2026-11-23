"""Read and write API key access."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timezone

from httpx import AsyncClient, Response
from sqlalchemy import func, select, text

from alertify.config import settings
from alertify.db.models.delivery import Channel
from alertify.db.models.enums import PingKind
from alertify.db.models.identity import ApiKey, Workspace
from alertify.db.models.monitoring import ChannelGroup, Monitor, Project
from alertify.db.session import session_factory
from alertify.pings import record_ping
from tests.conftest import _open_client, confirm_signup

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_READ_ONLY = "This API key is read-only."
_MONITOR_PUBLIC = {
    "id",
    "name",
    "status",
    "running",
    "project_id",
    "project_name",
    "tags",
    "grace_period_seconds",
    "schedule",
    "slug",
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
_PROJECT_PUBLIC = {
    "id",
    "name",
    "created_at",
    "updated_at",
    "badge_token",
    "badge_url",
    "monitors",
}


def _monitor(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "Nightly backup",
        "grace_period_seconds": 300,
        "schedule": _INTERVAL,
    }
    payload.update(overrides)
    return payload


def _ping_base() -> str:
    base = settings.ping_base_url
    if base.endswith("/"):
        base = base[:-1]
    return base


async def _signup(client: AsyncClient) -> dict[str, object]:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": "ada@example.com", "password": _PASSWORD},
    )
    assert response.status_code == 201
    return await confirm_signup(client, "ada@example.com")


async def _count(model: type) -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def _column(model: type, row_id: uuid.UUID, column: str) -> object:
    async with session_factory() as session:
        row = await session.get(model, row_id)
        assert row is not None
        return getattr(row, column)


def _assert_no_ping(body: str, *secrets_to_hide: str) -> None:
    for secret in secrets_to_hide:
        assert secret not in body


async def _bearer(
    client: AsyncClient,
    method: str,
    path: str,
    headers: dict[str, str],
    body: dict[str, object] | None = None,
) -> Response:
    if body is None:
        return await client.request(method, path, headers=headers)
    return await client.request(method, path, headers=headers, json=body)


async def test_read_only_key_lists_monitors_and_incidents_without_ping_url(
    client: AsyncClient,
) -> None:
    await _signup(client)
    generated = await client.post("/v1/workspace/ping-key")
    assert generated.status_code == 201
    ping_key = generated.json()["ping_key"]
    assert isinstance(ping_key, str)
    project = await client.post("/v1/projects", json={"name": "Ops"})
    assert project.status_code == 201
    project_body = project.json()
    assert "ping_key" not in project_body

    slugged = await client.post(
        "/v1/monitors",
        json=_monitor(
            project_id=project_body["id"],
            slug="nightly",
            tags=["db"],
        ),
    )
    bare = await client.post("/v1/monitors", json=_monitor(name="Bare"))
    assert slugged.status_code == 201
    assert bare.status_code == 201
    slugged_body = slugged.json()
    bare_body = bare.json()
    ping_token = slugged_body["ping_token"]
    ping_url = slugged_body["ping_url"]
    slug_ping_url = slugged_body["slug_ping_url"]
    assert slug_ping_url == f"{_ping_base()}/{ping_key}/nightly"
    assert bare_body["slug"] is None
    assert bare_body["description"] is None
    assert bare_body["project_id"] is not None
    assert bare_body["last_ping_at"] is None

    channel = await client.post(
        "/v1/channels",
        json={"name": "Mail", "type": "email", "config": {"to": "ada@example.com"}},
    )
    assert channel.status_code == 201

    created = await client.post(
        "/v1/api-keys",
        json={"name": "Reader", "access": "read"},
    )
    assert created.status_code == 201
    assert created.json()["access"] == "read"
    raw = created.json()["key"]
    headers = {"Authorization": f"Bearer {raw}"}

    listed_keys = await client.get("/v1/api-keys")
    assert listed_keys.status_code == 200
    assert listed_keys.json()[0]["access"] == "read"
    assert raw not in listed_keys.text

    async with _open_client() as bearer:
        monitors = await bearer.get("/v1/monitors", headers=headers)
        assert monitors.status_code == 200
        rows = monitors.json()
        assert {row["name"] for row in rows} == {"Nightly backup", "Bare"}
        by_name = {row["name"]: row for row in rows}
        nightly = by_name["Nightly backup"]
        plain = by_name["Bare"]
        assert set(nightly) == _MONITOR_PUBLIC
        assert set(plain) == _MONITOR_PUBLIC
        assert nightly["status"] == "new"
        assert nightly["schedule"] == _INTERVAL
        assert nightly["tags"] == ["db"]
        assert nightly["project_id"] == project_body["id"]
        assert nightly["project_name"] == "Ops"
        assert nightly["slug"] == "nightly"
        assert nightly["running"] is False
        assert nightly["description"] is None
        assert nightly["keyword_filtering"] is False
        assert nightly["failure_keywords"] == ""
        assert nightly["success_keywords"] == ""
        assert nightly["start_keywords"] == ""
        assert nightly["keyword_no_match"] == "failure"
        assert nightly["last_ping_at"] is None
        assert isinstance(nightly["badge_url"], str)
        assert nightly["badge_url"].endswith(nightly["badge_token"])
        assert nightly["tag_badges"] == [
            {"tag": "db", "badge_url": nightly["tag_badges"][0]["badge_url"]}
        ]
        assert plain["slug"] is None
        assert plain["project_id"] == bare_body["project_id"]
        assert plain["project_name"] == "Default"
        assert plain["description"] is None
        assert plain["keyword_filtering"] is False
        assert plain["failure_keywords"] == ""
        assert plain["success_keywords"] == ""
        assert plain["start_keywords"] == ""
        assert plain["keyword_no_match"] == "failure"
        assert plain["last_ping_at"] is None
        assert plain["tag_badges"] == []
        mail = {
            "id": channel.json()["id"],
            "name": "Mail",
            "type": "email",
            "enabled": True,
        }
        account_email = next(
            row for row in (await client.get("/v1/channels")).json() if row["name"] == "Email"
        )
        signup_email = {
            "id": account_email["id"],
            "name": "Email",
            "type": "email",
            "enabled": True,
        }
        assert nightly["alert_channels"] == [signup_email, mail]
        assert plain["alert_channels"] == [signup_email, mail]
        assert "ada@example.com" not in monitors.text
        _assert_no_ping(monitors.text, ping_token, ping_url, slug_ping_url, ping_key)

        one = await bearer.get(f"/v1/monitors/{slugged_body['id']}", headers=headers)
        assert one.status_code == 200
        assert set(one.json()) == _MONITOR_PUBLIC
        assert one.json()["name"] == "Nightly backup"
        _assert_no_ping(one.text, ping_token, ping_url, slug_ping_url, ping_key)

        projects = await bearer.get("/v1/projects", headers=headers)
        assert projects.status_code == 200
        ops = next(row for row in projects.json() if row["name"] == "Ops")
        assert set(ops) == _PROJECT_PUBLIC
        assert ops["badge_url"].endswith(ops["badge_token"])
        assert ops["monitors"] == [
            {
                "id": slugged_body["id"],
                "name": "Nightly backup",
                "status": "new",
                "running": False,
            }
        ]
        assert all(set(row) == _PROJECT_PUBLIC for row in projects.json())
        for row in projects.json():
            for item in row["monitors"]:
                assert set(item) == {"id", "name", "status", "running"}
        _assert_no_ping(projects.text, ping_token, ping_url, slug_ping_url, ping_key)

        workspace = await bearer.get("/v1/workspace", headers=headers)
        assert workspace.status_code == 200
        assert workspace.json()["report"] == "off"
        assert workspace.json()["reminder"] == "off"
        assert "ping_key" not in workspace.json()
        assert ping_key not in workspace.text

        channels = await bearer.get("/v1/channels", headers=headers)
        assert channels.status_code == 200
        assert channels.json()[0]["name"] == "Mail"
        assert channels.json()[0]["alert_mode"] == "down_and_recovery"

        pings = await bearer.get(
            f"/v1/monitors/{slugged_body['id']}/pings",
            headers=headers,
        )
        assert pings.status_code == 200
        assert pings.json() == []

    async with session_factory() as session:
        await record_ping(
            session,
            ping_token,
            PingKind.FAIL,
            datetime(2026, 4, 2, tzinfo=UTC),
        )
        await session.commit()

    async with _open_client() as bearer:
        incidents = await bearer.get(
            f"/v1/monitors/{slugged_body['id']}/incidents",
            headers=headers,
        )
        assert incidents.status_code == 200
        body = incidents.json()
        assert set(body) == {"current_month", "previous_month", "incidents"}
        assert len(body["incidents"]) == 1
        assert set(body["incidents"][0]) == {"id", "started_at", "resolved_at"}
        assert body["incidents"][0]["resolved_at"] is None
        assert set(body["current_month"]) == {
            "starts_at",
            "incident_count",
            "downtime_seconds",
            "uptime_percent",
        }
        _assert_no_ping(incidents.text, ping_token, ping_url, slug_ping_url, ping_key)

        after = await bearer.get(f"/v1/monitors/{slugged_body['id']}", headers=headers)
        assert after.status_code == 200
        assert after.json()["status"] == "down"
        assert after.json()["description"] is None
        _assert_no_ping(after.text, ping_token, ping_url, slug_ping_url, ping_key)

    session_monitor = await client.get(f"/v1/monitors/{slugged_body['id']}")
    assert session_monitor.status_code == 200
    assert session_monitor.json()["ping_url"] == ping_url
    assert session_monitor.json()["ping_token"] == ping_token
    assert session_monitor.json()["slug_ping_url"] == slug_ping_url
    session_workspace = await client.get("/v1/workspace")
    assert session_workspace.json()["ping_key"] == ping_key
    session_projects = await client.get("/v1/projects")
    assert all("ping_key" not in row for row in session_projects.json())


async def test_read_only_key_cannot_create_or_change(
    client: AsyncClient,
) -> None:
    await _signup(client)
    project = await client.post("/v1/projects", json={"name": "Ops"})
    monitor = await client.post("/v1/monitors", json=_monitor(name="Keep"))
    channel = await client.post(
        "/v1/channels",
        json={"name": "Mail", "type": "email", "config": {"to": "ada@example.com"}},
    )
    created = await client.post(
        "/v1/api-keys",
        json={"name": "Reader", "access": "read"},
    )
    assert project.status_code == 201
    assert monitor.status_code == 201
    assert channel.status_code == 201
    assert created.status_code == 201
    project_id = uuid.UUID(project.json()["id"])
    monitor_id = uuid.UUID(monitor.json()["id"])
    channel_id = uuid.UUID(channel.json()["id"])
    key_id = uuid.UUID(created.json()["id"])
    workspace = await client.get("/v1/workspace")
    assert workspace.status_code == 200
    workspace_id = uuid.UUID(workspace.json()["id"])
    headers = {"Authorization": f"Bearer {created.json()['key']}"}
    before = {
        "monitors": await _count(Monitor),
        "projects": await _count(Project),
        "channels": await _count(Channel),
        "groups": await _count(ChannelGroup),
        "keys": await _count(ApiKey),
        "name": await _column(Monitor, monitor_id, "name"),
        "status": await _column(Monitor, monitor_id, "status"),
        "updated_at": await _column(Monitor, monitor_id, "updated_at"),
        "project_name": await _column(Project, project_id, "name"),
        "project_updated_at": await _column(Project, project_id, "updated_at"),
        "channel_name": await _column(Channel, channel_id, "name"),
        "channel_updated_at": await _column(Channel, channel_id, "updated_at"),
        "revoked_at": await _column(ApiKey, key_id, "revoked_at"),
        "report": await _column(Workspace, workspace_id, "report"),
        "workspace_updated_at": await _column(Workspace, workspace_id, "updated_at"),
    }

    calls: list[tuple[str, str, dict[str, object] | None]] = [
        ("POST", "/v1/monitors", _monitor(name="Nope")),
        ("POST", f"/v1/monitors/{monitor_id}/clone", None),
        ("PATCH", f"/v1/monitors/{monitor_id}", {"name": "Renamed"}),
        ("POST", f"/v1/monitors/{monitor_id}/pause", None),
        ("POST", f"/v1/monitors/{monitor_id}/resume", None),
        ("POST", f"/v1/monitors/{monitor_id}/test", None),
        ("PUT", f"/v1/monitors/{monitor_id}/channels", {"channel_ids": []}),
        ("PUT", f"/v1/monitors/{monitor_id}/groups", {"group_ids": []}),
        (
            "POST",
            "/v1/channel-groups",
            {"name": "Nope", "channel_ids": [str(channel_id)]},
        ),
        ("PATCH", f"/v1/channel-groups/{uuid.uuid4()}", {"name": "Nope"}),
        ("DELETE", f"/v1/channel-groups/{uuid.uuid4()}", None),
        ("DELETE", f"/v1/monitors/{monitor_id}", None),
        ("POST", "/v1/projects", {"name": "Extra"}),
        ("PATCH", f"/v1/projects/{project_id}", {"name": "Renamed"}),
        ("DELETE", f"/v1/projects/{project_id}", None),
        (
            "POST",
            "/v1/channels",
            {"name": "Other", "type": "email", "config": {"to": "ada@example.com"}},
        ),
        ("PATCH", f"/v1/channels/{channel_id}", {"name": "Renamed"}),
        ("POST", f"/v1/channels/{channel_id}/test", None),
        ("DELETE", f"/v1/channels/{channel_id}", None),
        ("POST", "/v1/api-keys", {"name": "Another", "access": "write"}),
        ("GET", "/v1/api-keys", None),
        ("POST", f"/v1/api-keys/{key_id}/revoke", None),
        ("PATCH", "/v1/workspace", {"report": "weekly"}),
        ("POST", "/v1/workspace/ping-key", None),
        ("POST", "/v1/workspace/ping-key/regenerate", None),
    ]
    async with _open_client() as bearer:
        for method, path, body in calls:
            response = await _bearer(bearer, method, path, headers, body)
            assert response.status_code == 403, path
            assert response.json() == {"detail": _READ_ONLY}
            assert isinstance(response.json()["detail"], str)

    assert await _count(Monitor) == before["monitors"]
    assert await _count(Project) == before["projects"]
    assert await _count(Channel) == before["channels"]
    assert await _count(ChannelGroup) == before["groups"]
    assert await _count(ApiKey) == before["keys"]
    assert await _column(Monitor, monitor_id, "name") == before["name"]
    assert await _column(Monitor, monitor_id, "status") == before["status"]
    assert await _column(Monitor, monitor_id, "updated_at") == before["updated_at"]
    assert await _column(Project, project_id, "name") == before["project_name"]
    assert await _column(Project, project_id, "updated_at") == before["project_updated_at"]
    assert await _column(Channel, channel_id, "name") == before["channel_name"]
    assert await _column(Channel, channel_id, "updated_at") == before["channel_updated_at"]
    assert await _column(ApiKey, key_id, "revoked_at") == before["revoked_at"]
    assert await _column(Workspace, workspace_id, "report") == "off"
    assert await _column(Workspace, workspace_id, "ping_key") is None
    assert await _column(Workspace, workspace_id, "updated_at") == before["workspace_updated_at"]

    unchanged = await client.get(f"/v1/monitors/{monitor_id}")
    assert unchanged.status_code == 200
    assert unchanged.json()["name"] == "Keep"
    assert unchanged.json()["status"] == "new"
    assert unchanged.json()["ping_url"] == monitor.json()["ping_url"]


async def test_write_key_creates_a_monitor_and_receives_the_ping_url(
    client: AsyncClient,
) -> None:
    signed = await _signup(client)
    workspace = signed["workspace"]
    user = signed["user"]
    assert isinstance(workspace, dict)
    assert isinstance(user, dict)
    explicit = await client.post(
        "/v1/api-keys",
        json={"name": "Writer", "access": "write"},
    )
    omitted = await client.post("/v1/api-keys", json={"name": "Omitted"})
    assert explicit.status_code == 201
    assert omitted.status_code == 201
    assert explicit.json()["access"] == "write"
    assert omitted.json()["access"] == "write"
    assert "key" in explicit.json()
    assert "key" not in (await client.get("/v1/api-keys")).json()[0]

    raw_default = "afy_" + secrets.token_urlsafe(32)
    digest = hashlib.sha256(raw_default.encode("utf-8")).hexdigest()
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO api_keys (
                    workspace_id, created_by_user_id, name, key_prefix, key_hash
                )
                VALUES (
                    :workspace_id, :user_id, 'defaulted', :prefix, :key_hash
                )
                """
            ),
            {
                "workspace_id": uuid.UUID(str(workspace["id"])),
                "user_id": uuid.UUID(str(user["id"])),
                "prefix": raw_default[:12],
                "key_hash": digest,
            },
        )
        await session.commit()
    async with session_factory() as session:
        stored = await session.scalar(select(ApiKey.access).where(ApiKey.key_hash == digest))
    assert stored == "write"

    async with _open_client() as bearer:
        for raw in (explicit.json()["key"], omitted.json()["key"], raw_default):
            headers = {"Authorization": f"Bearer {raw}"}
            created = await bearer.post(
                "/v1/monitors",
                json=_monitor(),
                headers=headers,
            )
            assert created.status_code == 201
            body = created.json()
            assert isinstance(body["ping_token"], str)
            assert body["ping_url"] == f"{_ping_base()}/{body['ping_token']}"
            assert "slug_ping_url" in body
            fetched = await bearer.get(f"/v1/monitors/{body['id']}", headers=headers)
            assert fetched.status_code == 200
            assert fetched.json()["ping_url"] == body["ping_url"]
            assert fetched.json()["ping_token"] == body["ping_token"]
            project = await bearer.post(
                "/v1/projects",
                json={"name": "Ops"},
                headers=headers,
            )
            assert project.status_code == 201
            assert "ping_key" not in project.json()
            projects = await bearer.get("/v1/projects", headers=headers)
            assert projects.status_code == 200
            assert all("ping_key" not in row for row in projects.json())
            workspace = await bearer.get("/v1/workspace", headers=headers)
            assert workspace.status_code == 200
            assert "ping_key" in workspace.json()


async def test_rejected_access_inserts_nothing(client: AsyncClient) -> None:
    await _signup(client)
    assert await _count(ApiKey) == 0
    for access in (None, "admin", "", "WRITE", 1, True):
        response = await client.post(
            "/v1/api-keys",
            json={"name": "CI", "access": access},
        )
        assert response.status_code == 422
    assert await _count(ApiKey) == 0
