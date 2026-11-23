"""Project create, list, rename, and delete."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from alertify.auth.service import signup
from alertify.config import settings
from alertify.db.models.monitoring import Badge, Monitor, Project
from alertify.db.session import session_factory
from alertify.monitors import create_monitor
from alertify.pings import PingRateLimiter
from services.ingest.main import app as ingest_app
from tests.conftest import _open_client, confirm_signup

UTC = timezone.utc

_PASSWORD = "correct-horse"
_KEYS = {
    "id",
    "name",
    "created_at",
    "updated_at",
    "badge_token",
    "badge_url",
    "monitors",
}
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}


def _badge_url(token: str) -> str:
    base = settings.badge_base_url
    if base.endswith("/"):
        base = base[:-1]
    return f"{base}/{token}"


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


async def _count(model: type) -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_create_list_rename_and_delete(client: AsyncClient) -> None:
    await _signup(client)
    created = [
        await client.post("/v1/projects", json={"name": "  Bravo  "}),
        await client.post("/v1/projects", json={"name": "Alpha"}),
        await client.post("/v1/projects", json={"name": "Same"}),
        await client.post("/v1/projects", json={"name": "Same"}),
    ]
    assert [response.status_code for response in created] == [201, 201, 201, 201]
    bodies = [response.json() for response in created]
    for body in bodies:
        assert set(body) == _KEYS
        assert isinstance(body["badge_token"], str)
        assert len(body["badge_token"]) >= 32
        assert body["badge_url"] == _badge_url(body["badge_token"])
        assert "?" not in body["badge_url"]
        assert "ping_key" not in body
        assert body["monitors"] == []
    assert bodies[0]["name"] == "Bravo"
    bravo_id, alpha_id, same_a, same_b = (body["id"] for body in bodies)
    default_id = next(row["id"] for row in (await client.get("/v1/projects")).json() if row["name"] == "Default")

    listed = await client.get("/v1/projects")
    assert listed.status_code == 200
    rows = listed.json()
    assert [row["name"] for row in rows] == ["Alpha", "Bravo", "Default", "Same", "Same"]
    assert [row["id"] for row in rows] == [alpha_id, bravo_id, default_id, *sorted([same_a, same_b])]

    renamed = await client.patch(f"/v1/projects/{bravo_id}", json={"name": "  Zulu  "})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Zulu"
    assert renamed.json()["id"] == bravo_id
    assert "ping_key" not in renamed.json()
    listed = await client.get("/v1/projects")
    assert [row["name"] for row in listed.json()] == ["Alpha", "Default", "Same", "Same", "Zulu"]

    deleted = await client.delete(f"/v1/projects/{same_a}")
    assert deleted.status_code == 204
    assert deleted.content == b""
    remaining = await client.get("/v1/projects")
    assert [row["id"] for row in remaining.json()] == [alpha_id, default_id, same_b, bravo_id]
    assert await _count(Project) == 4


async def test_delete_project_keeps_monitors_until_the_project_is_empty(client: AsyncClient) -> None:
    await _signup(client)
    project = await client.post("/v1/projects", json={"name": "Ops"})
    assert project.status_code == 201
    project_id = project.json()["id"]
    grouped = await client.post(
        "/v1/monitors",
        json=_monitor(name="Grouped", project_id=project_id, slug="nightly"),
    )
    assert grouped.status_code == 201
    grouped_id = grouped.json()["id"]
    assert grouped.json()["project_id"] == project_id
    assert grouped.json()["slug"] == "nightly"
    monitors_before = await _count(Monitor)
    projects_before = await _count(Project)

    deleted = await client.delete(f"/v1/projects/{project_id}")
    assert deleted.status_code == 400
    assert deleted.json() == {"detail": "Move or delete this project's monitors first"}
    assert await _count(Project) == projects_before
    assert await _count(Monitor) == monitors_before
    fetched = await client.get(f"/v1/monitors/{grouped_id}")
    assert fetched.status_code == 200
    assert fetched.json()["name"] == "Grouped"
    assert fetched.json()["project_id"] == project_id
    assert fetched.json()["slug"] == "nightly"

    removed = await client.delete(f"/v1/monitors/{grouped_id}")
    assert removed.status_code == 204
    empty = await client.delete(f"/v1/projects/{project_id}")
    assert empty.status_code == 204
    assert empty.content == b""
    assert await _count(Project) == projects_before - 1
    async with session_factory() as session:
        badge = await session.scalar(select(Badge).where(Badge.project_id == uuid.UUID(project_id)))
    assert badge is None


async def test_other_workspace_project_is_not_found(client: AsyncClient) -> None:
    await _signup(client)
    async with _open_client() as other:
        await _signup(other, name="Bea", email="bea@example.com")
        created = await other.post("/v1/projects", json={"name": "Theirs"})
        assert created.status_code == 201
        project_id = created.json()["id"]

        renamed = await client.patch(
            f"/v1/projects/{project_id}",
            json={"name": "Stolen"},
        )
        deleted = await client.delete(f"/v1/projects/{project_id}")
        assert renamed.status_code == 404
        assert renamed.json() == {"detail": "Project not found"}
        assert deleted.status_code == 404
        assert deleted.json() == {"detail": "Project not found"}

        still = await other.get("/v1/projects")
        assert still.status_code == 200
        assert [row["name"] for row in still.json()] == ["Default", "Theirs"]
        assert [row["name"] for row in (await client.get("/v1/projects")).json()] == ["Default"]
        missing = uuid.uuid4()
        assert (await client.delete(f"/v1/projects/{missing}")).status_code == 404


async def test_blank_project_name_inserts_nothing(client: AsyncClient) -> None:
    await _signup(client)
    assert await _count(Project) == 1
    for name in ("", "   ", "x" * 201):
        response = await client.post("/v1/projects", json={"name": name})
        assert response.status_code == 400
        assert response.json() == {"detail": "Name must be between 1 and 200 characters."}
    missing = await client.post("/v1/projects", json={})
    assert missing.status_code == 422
    assert await _count(Project) == 1

    wide = "n" * 200
    created = await client.post("/v1/projects", json={"name": f"  {wide}  "})
    assert created.status_code == 201
    assert created.json()["name"] == wide
    project_id = created.json()["id"]
    assert await _count(Project) == 2

    for name in ("", "   ", "x" * 201):
        response = await client.patch(f"/v1/projects/{project_id}", json={"name": name})
        assert response.status_code == 400
        assert response.json() == {"detail": "Name must be between 1 and 200 characters."}
    assert await _count(Project) == 2
    names = [row["name"] for row in (await client.get("/v1/projects")).json()]
    assert names == ["Default", wide]


async def test_workspace_ping_key_generate_and_regenerate(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _signup(client)
    missing = await client.post("/v1/workspace/ping-key/regenerate")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "Ping key not found"}
    assert (await client.get("/v1/workspace")).json()["ping_key"] is None

    with caplog.at_level(logging.DEBUG):
        created = await client.post("/v1/workspace/ping-key")
    assert created.status_code == 201
    key = created.json()["ping_key"]
    assert isinstance(key, str) and len(key) >= 32
    assert key not in caplog.text
    assert set(created.json()) >= {"id", "name", "report", "reminder", "ping_key"}
    again = await client.post("/v1/workspace/ping-key")
    assert again.status_code == 409
    assert again.json() == {"detail": "A ping key already exists"}
    assert (await client.get("/v1/workspace")).json()["ping_key"] == key

    monitor = await client.post("/v1/monitors", json=_monitor(slug="nightly"))
    assert monitor.status_code == 201
    assert monitor.json()["slug"] == "nightly"
    assert monitor.json()["slug_ping_url"].endswith("/nightly")
    token = monitor.json()["ping_token"]
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        regenerated = await client.post("/v1/workspace/ping-key/regenerate")
    assert regenerated.status_code == 200
    new_key = regenerated.json()["ping_key"]
    assert isinstance(new_key, str) and new_key != key and len(new_key) >= 32
    assert new_key not in caplog.text
    assert key not in caplog.text
    fetched = await client.get(f"/v1/monitors/{monitor.json()['id']}")
    assert fetched.json()["ping_token"] == token
    assert fetched.json()["slug_ping_url"].endswith(f"/{new_key}/nightly")


async def test_ping_key_skips_existing_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    from alertify.workspaces import generate_workspace_ping_key

    async with session_factory() as session:
        owner = await signup(session, "Ada", "ping-key@example.com", _PASSWORD)
        monitor = await create_monitor(
            session,
            owner.workspace.id,
            name="One",
            grace_period_seconds=300,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=datetime(2026, 1, 1, tzinfo=UTC),
        )
        badge = await session.scalar(select(Badge).where(Badge.workspace_id == owner.workspace.id))
        assert badge is not None
        fresh = "p" * 43
        issued = iter([monitor.ping_token, badge.token, fresh])

        def token_urlsafe(nbytes: int) -> str:
            assert nbytes == 32
            return next(issued)

        monkeypatch.setattr("alertify.workspaces.ping_key.secrets.token_urlsafe", token_urlsafe)
        workspace = await generate_workspace_ping_key(session, owner.workspace.id)
        assert workspace.ping_key == fresh
        assert workspace.ping_key not in {monitor.ping_token, badge.token}
        assert monitor.ping_token != fresh
        await session.commit()


@pytest.fixture
async def ingest() -> AsyncIterator[AsyncClient]:
    ingest_app.state.limiter = PingRateLimiter()
    ingest_app.state.ip_limiter = PingRateLimiter(per_minute=1_000_000, burst=1_000_000)
    ingest_app.state.process_limiter = PingRateLimiter(per_minute=1_000_000, burst=1_000_000)
    transport = ASGITransport(app=ingest_app)
    async with AsyncClient(transport=transport, base_url="http://ingest") as ingest_client:
        yield ingest_client


async def test_project_monitors_follow_the_monitor_list(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, email="project-monitors@example.com")
    fresh = await client.post("/v1/projects", json={"name": "Fresh"})
    ops = await client.post("/v1/projects", json={"name": "Ops"})
    other = await client.post("/v1/projects", json={"name": "Other"})
    assert [response.status_code for response in (fresh, ops, other)] == [201, 201, 201]
    assert fresh.json()["monitors"] == []
    ops_id = ops.json()["id"]
    other_id = other.json()["id"]

    bravo = await client.post("/v1/monitors", json=_monitor(name="Bravo", project_id=ops_id))
    alpha = await client.post("/v1/monitors", json=_monitor(name="Alpha", project_id=ops_id))
    same_a = await client.post("/v1/monitors", json=_monitor(name="Same", project_id=ops_id))
    same_b = await client.post("/v1/monitors", json=_monitor(name="Same", project_id=ops_id))
    elsewhere = await client.post(
        "/v1/monitors",
        json=_monitor(name="Elsewhere", project_id=other_id),
    )
    assert alpha.status_code == 201
    assert bravo.status_code == 201
    assert same_a.status_code == 201
    assert same_b.status_code == 201
    assert elsewhere.status_code == 201
    token = alpha.json()["ping_token"]
    started = await ingest.post(f"/ping/{token}/start")
    assert started.status_code == 200

    monitor_rows = {row["id"]: row for row in (await client.get("/v1/monitors")).json()}
    projects = await client.get("/v1/projects")
    assert projects.status_code == 200
    by_id = {row["id"]: row for row in projects.json()}
    ops_monitors = by_id[ops_id]["monitors"]
    same_ids = sorted([same_a.json()["id"], same_b.json()["id"]])
    assert [item["name"] for item in ops_monitors] == ["Alpha", "Bravo", "Same", "Same"]
    assert [item["id"] for item in ops_monitors if item["name"] == "Same"] == same_ids
    assert ops_monitors[0]["status"] == "new"
    assert ops_monitors[0]["running"] is True
    for item in ops_monitors:
        assert set(item) == {"id", "name", "status", "running"}
        assert item["status"] == monitor_rows[item["id"]]["status"]
        assert item["running"] is monitor_rows[item["id"]]["running"]
    assert by_id[other_id]["monitors"] == [
        {
            "id": elsewhere.json()["id"],
            "name": "Elsewhere",
            "status": monitor_rows[elsewhere.json()["id"]]["status"],
            "running": monitor_rows[elsewhere.json()["id"]]["running"],
        }
    ]
    assert by_id[fresh.json()["id"]]["monitors"] == []
    assert token not in projects.text

    renamed = await client.patch(f"/v1/projects/{ops_id}", json={"name": "  Ops West  "})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Ops West"
    assert renamed.json()["monitors"] == ops_monitors
    assert renamed.json()["monitors"][0]["running"] is True
    listed = await client.get("/v1/projects")
    west = next(row for row in listed.json() if row["id"] == ops_id)
    assert west["name"] == "Ops West"
    assert west["monitors"] == ops_monitors


async def test_projects_require_a_session() -> None:
    async with _open_client() as anon:
        response = await anon.get("/v1/projects")
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
