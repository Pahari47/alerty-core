"""Project create, list, rename, and delete."""

from __future__ import annotations

import uuid

from httpx import AsyncClient
from sqlalchemy import func, select

from alertify.config import settings
from alertify.db.models.monitoring import Monitor, Project
from alertify.db.session import session_factory
from tests.conftest import _open_client

_PASSWORD = "correct-horse"
_KEYS = {"id", "name", "created_at", "updated_at", "badge_token", "badge_url"}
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
    assert bodies[0]["name"] == "Bravo"
    bravo_id, alpha_id, same_a, same_b = (body["id"] for body in bodies)

    listed = await client.get("/v1/projects")
    assert listed.status_code == 200
    rows = listed.json()
    assert [row["name"] for row in rows] == ["Alpha", "Bravo", "Same", "Same"]
    assert [row["id"] for row in rows] == [alpha_id, bravo_id, *sorted([same_a, same_b])]

    renamed = await client.patch(f"/v1/projects/{bravo_id}", json={"name": "  Zulu  "})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Zulu"
    assert renamed.json()["id"] == bravo_id
    listed = await client.get("/v1/projects")
    assert [row["name"] for row in listed.json()] == ["Alpha", "Same", "Same", "Zulu"]

    deleted = await client.delete(f"/v1/projects/{same_a}")
    assert deleted.status_code == 204
    assert deleted.content == b""
    remaining = await client.get("/v1/projects")
    assert [row["id"] for row in remaining.json()] == [alpha_id, same_b, bravo_id]
    assert await _count(Project) == 3


async def test_delete_project_ungroups_its_monitors(client: AsyncClient) -> None:
    await _signup(client)
    project = await client.post("/v1/projects", json={"name": "Ops"})
    assert project.status_code == 201
    project_id = project.json()["id"]
    grouped = await client.post(
        "/v1/monitors",
        json=_monitor(name="Grouped", project_id=project_id),
    )
    loose = await client.post("/v1/monitors", json=_monitor(name="Loose"))
    assert grouped.status_code == 201
    assert loose.status_code == 201
    grouped_id = grouped.json()["id"]
    assert grouped.json()["project_id"] == project_id
    monitors_before = await _count(Monitor)

    deleted = await client.delete(f"/v1/projects/{project_id}")
    assert deleted.status_code == 204
    assert await _count(Project) == 0
    assert await _count(Monitor) == monitors_before

    fetched = await client.get(f"/v1/monitors/{grouped_id}")
    assert fetched.status_code == 200
    assert fetched.json()["name"] == "Grouped"
    assert fetched.json()["project_id"] is None
    assert (await client.get(f"/v1/monitors/{loose.json()['id']}")).json()["name"] == "Loose"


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
        assert [row["name"] for row in still.json()] == ["Theirs"]
        assert (await client.get("/v1/projects")).json() == []
        missing = uuid.uuid4()
        assert (await client.delete(f"/v1/projects/{missing}")).status_code == 404


async def test_blank_project_name_inserts_nothing(client: AsyncClient) -> None:
    await _signup(client)
    assert await _count(Project) == 0
    for name in ("", "   ", "x" * 201):
        response = await client.post("/v1/projects", json={"name": name})
        assert response.status_code == 400
        assert response.json() == {"detail": "Name must be between 1 and 200 characters."}
    missing = await client.post("/v1/projects", json={})
    assert missing.status_code == 422
    assert await _count(Project) == 0

    wide = "n" * 200
    created = await client.post("/v1/projects", json={"name": f"  {wide}  "})
    assert created.status_code == 201
    assert created.json()["name"] == wide
    project_id = created.json()["id"]
    assert await _count(Project) == 1

    for name in ("", "   ", "x" * 201):
        response = await client.patch(f"/v1/projects/{project_id}", json={"name": name})
        assert response.status_code == 400
        assert response.json() == {"detail": "Name must be between 1 and 200 characters."}
    assert await _count(Project) == 1
    assert (await client.get("/v1/projects")).json()[0]["name"] == wide


async def test_projects_require_a_session() -> None:
    async with _open_client() as anon:
        response = await anon.get("/v1/projects")
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
