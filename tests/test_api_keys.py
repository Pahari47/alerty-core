"""API key create, list, revoke, and bearer authentication."""

from __future__ import annotations

import hashlib
import uuid

from httpx import AsyncClient
from sqlalchemy import func, select

from alertify.db.models.identity import ApiKey
from alertify.db.session import session_factory
from tests.conftest import _open_client, confirm_signup

_PASSWORD = "correct-horse"
_CREATE_KEYS = {
    "id",
    "name",
    "prefix",
    "key",
    "access",
    "created_at",
    "last_used_at",
    "revoked_at",
}
_LIST_KEYS = {
    "id",
    "name",
    "prefix",
    "access",
    "created_at",
    "last_used_at",
    "revoked_at",
}
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}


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


async def _stored_key(key_id: uuid.UUID) -> dict[str, object]:
    async with session_factory() as session:
        row = await session.get(ApiKey, key_id)
        assert row is not None
        return {
            "name": row.name,
            "key_prefix": row.key_prefix,
            "key_hash": row.key_hash,
            "access": row.access,
            "last_used_at": row.last_used_at,
            "revoked_at": row.revoked_at,
            "created_by_user_id": row.created_by_user_id,
        }


async def test_create_stores_hash_and_list_omits_secret(client: AsyncClient) -> None:
    await _signup(client)
    me = await client.get("/v1/auth/me")
    assert me.status_code == 200
    user_id = uuid.UUID(me.json()["user"]["id"])

    created = await client.post("/v1/api-keys", json={"name": "  CI  "})
    assert created.status_code == 201
    body = created.json()
    assert set(body) == _CREATE_KEYS
    assert body["name"] == "CI"
    assert body["access"] == "write"
    assert body["last_used_at"] is None
    assert body["revoked_at"] is None
    raw = body["key"]
    assert isinstance(raw, str)
    assert raw.startswith(body["prefix"])
    assert body["prefix"] == raw[:12]
    assert raw.startswith("afy_")
    assert len(body["prefix"]) == 12

    stored = await _stored_key(uuid.UUID(body["id"]))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    assert stored["key_hash"] == digest
    assert stored["key_prefix"] == body["prefix"]
    assert stored["name"] == "CI"
    assert stored["access"] == "write"
    assert stored["created_by_user_id"] == user_id
    assert stored["last_used_at"] is None
    assert stored["revoked_at"] is None
    for value in (stored["name"], stored["key_prefix"], stored["key_hash"]):
        assert isinstance(value, str)
        assert raw not in value

    listed = await client.get("/v1/api-keys")
    assert listed.status_code == 200
    rows = listed.json()
    assert len(rows) == 1
    assert set(rows[0]) == _LIST_KEYS
    assert rows[0]["id"] == body["id"]
    assert rows[0]["prefix"] == body["prefix"]
    assert rows[0]["access"] == "write"
    assert raw not in str(rows[0])


async def test_blank_name_inserts_nothing(client: AsyncClient) -> None:
    await _signup(client)
    assert await _count(ApiKey) == 0
    for name in ("", "   ", "x" * 201):
        response = await client.post("/v1/api-keys", json={"name": name})
        assert response.status_code == 400
        assert response.json() == {"detail": "Name must be between 1 and 200 characters."}
    missing = await client.post("/v1/api-keys", json={})
    assert missing.status_code == 422
    assert await _count(ApiKey) == 0

    wide = "n" * 200
    created = await client.post("/v1/api-keys", json={"name": f"  {wide}  "})
    assert created.status_code == 201
    assert created.json()["name"] == wide
    assert await _count(ApiKey) == 1


async def test_bearer_key_can_call_workspace_routes(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/api-keys", json={"name": "CI"})
    assert created.status_code == 201
    raw = created.json()["key"]
    headers = {"Authorization": f"Bearer {raw}"}

    async with _open_client() as bearer:
        project = await bearer.post(
            "/v1/projects",
            json={"name": "Ops"},
            headers=headers,
        )
        assert project.status_code == 201
        assert project.json()["name"] == "Ops"

        monitor = await bearer.post("/v1/monitors", json=_monitor(), headers=headers)
        assert monitor.status_code == 201
        monitor_id = monitor.json()["id"]
        pings = await bearer.get(f"/v1/monitors/{monitor_id}/pings", headers=headers)
        incidents = await bearer.get(
            f"/v1/monitors/{monitor_id}/incidents",
            headers=headers,
        )
        assert pings.status_code == 200
        assert incidents.status_code == 200
        assert isinstance(pings.json(), list)
        payload = incidents.json()
        assert isinstance(payload, dict)
        assert isinstance(payload["incidents"], list)

        channel = await bearer.post(
            "/v1/channels",
            json={"name": "Mail", "type": "email", "config": {"to": "ada@example.com"}},
            headers=headers,
        )
        assert channel.status_code == 201

        second = await bearer.post(
            "/v1/api-keys",
            json={"name": "Other"},
            headers=headers,
        )
        assert second.status_code == 201
        assert set(second.json()) == _CREATE_KEYS
        assert second.json()["key"].startswith(second.json()["prefix"])
        assert second.json()["key"] != raw

    cookie_project = await client.post("/v1/projects", json={"name": "From cookie"})
    assert cookie_project.status_code == 201
    assert cookie_project.json()["name"] == "From cookie"


async def test_bearer_is_used_when_a_cookie_is_also_sent(client: AsyncClient) -> None:
    await _signup(client)
    owned = await client.post("/v1/projects", json={"name": "Alpha"})
    assert owned.status_code == 201
    created = await client.post("/v1/api-keys", json={"name": "CI"})
    assert created.status_code == 201
    raw = created.json()["key"]

    async with _open_client() as other:
        await _signup(other, name="Bea", email="bea@example.com")
        theirs = await other.post("/v1/projects", json={"name": "Beta"})
        assert theirs.status_code == 201
        listed = await other.get(
            "/v1/projects",
            headers={"Authorization": f"Bearer {raw}"},
        )
    assert listed.status_code == 200
    assert [row["name"] for row in listed.json()] == ["Alpha", "Default"]


async def test_other_workspace_monitor_is_not_found(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/api-keys", json={"name": "A"})
    assert created.status_code == 201
    raw = created.json()["key"]

    async with _open_client() as other:
        await _signup(other, name="Bea", email="bea@example.com")
        monitor = await other.post("/v1/monitors", json=_monitor())
        assert monitor.status_code == 201
        monitor_id = monitor.json()["id"]

    async with _open_client() as bearer:
        response = await bearer.get(
            f"/v1/monitors/{monitor_id}",
            headers={"Authorization": f"Bearer {raw}"},
        )
    assert response.status_code == 404
    assert response.json() == {"detail": "Monitor not found"}


async def test_revoke_hides_the_key_and_rejects_a_second_revoke(
    client: AsyncClient,
) -> None:
    await _signup(client)
    created = await client.post("/v1/api-keys", json={"name": "CI"})
    assert created.status_code == 201
    body = created.json()
    key_id = body["id"]
    raw = body["key"]

    async with _open_client() as other:
        await _signup(other, name="Bea", email="bea@example.com")
        foreign = await other.post(f"/v1/api-keys/{key_id}/revoke")
    assert foreign.status_code == 404
    assert foreign.json() == {"detail": "API key not found"}

    revoked = await client.post(f"/v1/api-keys/{key_id}/revoke")
    assert revoked.status_code == 200
    assert set(revoked.json()) == _LIST_KEYS
    assert revoked.json()["id"] == key_id
    assert revoked.json()["prefix"] == body["prefix"]
    assert revoked.json()["revoked_at"] is not None
    assert revoked.json()["access"] == "write"
    assert "key" not in revoked.json()

    again = await client.post(f"/v1/api-keys/{key_id}/revoke")
    assert again.status_code == 409
    assert again.json() == {"detail": "API key is already revoked."}

    listed = await client.get("/v1/api-keys")
    assert listed.status_code == 200
    assert len(listed.json()) == 1
    assert listed.json()[0]["revoked_at"] == revoked.json()["revoked_at"]
    assert "key" not in listed.json()[0]

    async with _open_client() as bearer:
        denied = await bearer.get(
            "/v1/projects",
            headers={"Authorization": f"Bearer {raw}"},
        )
    assert denied.status_code == 401
    assert denied.json() == {"detail": "Not authenticated"}


async def test_auth_me_rejects_bearer_without_cookie() -> None:
    async with _open_client() as owner:
        await _signup(owner)
        created = await owner.post("/v1/api-keys", json={"name": "CI"})
        assert created.status_code == 201
        raw = created.json()["key"]
    async with _open_client() as bearer:
        response = await bearer.get(
            "/v1/auth/me",
            headers={"Authorization": f"Bearer {raw}"},
        )
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}


async def test_projects_require_a_caller() -> None:
    async with _open_client() as anon:
        response = await anon.get("/v1/projects")
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}


async def test_bearer_get_sets_last_used_at(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/api-keys", json={"name": "CI"})
    assert created.status_code == 201
    raw = created.json()["key"]
    key_id = uuid.UUID(created.json()["id"])
    assert created.json()["last_used_at"] is None
    assert (await _stored_key(key_id))["last_used_at"] is None

    async with _open_client() as bearer:
        response = await bearer.get(
            "/v1/projects",
            headers={"Authorization": f"bearer {raw}"},
        )
    assert response.status_code == 200
    assert (await _stored_key(key_id))["last_used_at"] is not None


async def test_authorization_must_be_bearer(client: AsyncClient) -> None:
    await _signup(client)
    for value in ("Basic abc", "Bearer", "Bearer one two"):
        response = await client.get("/v1/projects", headers={"Authorization": value})
        assert response.status_code == 401
        assert response.json() == {"detail": "Not authenticated"}
