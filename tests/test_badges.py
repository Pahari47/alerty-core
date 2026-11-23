"""Public status badges for a monitor, a project, and a tag."""

from __future__ import annotations

import secrets
from datetime import datetime, timezone

from httpx import AsyncClient, Response

from alertify.config import Settings, settings
from alertify.db.models.enums import PingKind
from alertify.pings import record_ping
from alertify.db.session import session_factory
from tests.conftest import _open_client, confirm_signup

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_BAD_FORMAT = "Format must be svg, json, or shields."


def _monitor(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "Nightly backup",
        "grace_period_seconds": 300,
        "schedule": _INTERVAL,
    }
    payload.update(overrides)
    return payload


def _join(base: str, token: str) -> str:
    if base.endswith("/"):
        base = base[:-1]
    return f"{base}/{token}"


def _badge_url(token: str) -> str:
    return _join(settings.badge_base_url, token)


def _ping_url(token: str) -> str:
    return _join(settings.ping_base_url, token)


async def _signup(client: AsyncClient, *, name: str = "Ada", email: str = "ada@example.com") -> None:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": name, "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    await confirm_signup(client, email)


async def _ping(token: str, kind: PingKind) -> None:
    async with session_factory() as session:
        await record_ping(session, token, kind, datetime.now(UTC))
        await session.commit()


async def _get_badge(client: AsyncClient, token: str, fmt: str | None = None) -> Response:
    params = None if fmt is None else {"format": fmt}
    return await client.get(f"/badge/{token}", params=params)


def _assert_no_ping(response: Response, ping_token: str, ping_url: str) -> None:
    assert ping_token not in response.text
    assert ping_url not in response.text


def _assert_cache(response: Response, content_type: str) -> None:
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["content-type"].split(";")[0] == content_type


async def test_new_monitor_and_project_get_badge_tokens(client: AsyncClient) -> None:
    assert Settings.model_fields["badge_base_url"].default == "http://localhost:8000/badge"
    await _signup(client)
    project = await client.post("/v1/projects", json={"name": "Ops"})
    assert project.status_code == 201
    project_body = project.json()
    empty = await _get_badge(client, project_body["badge_token"], "json")
    assert empty.json() == {"label": "Ops", "status": "no monitors"}
    created = await client.post(
        "/v1/monitors",
        json=_monitor(project_id=project_body["id"], tags=["Billing", "Nightly"]),
    )
    assert created.status_code == 201
    body = created.json()
    ping_token = body["ping_token"]
    assert len(body["badge_token"]) >= 32
    assert len(project_body["badge_token"]) >= 32
    assert body["badge_token"] != ping_token
    assert project_body["badge_token"] != ping_token
    assert body["badge_token"] != body["id"]
    assert project_body["badge_token"] != body["badge_token"]
    assert body["badge_url"] == _badge_url(body["badge_token"])
    assert project_body["badge_url"] == _badge_url(project_body["badge_token"])
    assert "?" not in body["badge_url"]
    assert "?" not in project_body["badge_url"]
    assert [item["tag"] for item in body["tag_badges"]] == ["billing", "nightly"]
    assert body["tag_badges"][0]["badge_url"] == _badge_url(
        body["tag_badges"][0]["badge_url"].rsplit("/", 1)[-1]
    )

    listed = await client.get("/v1/projects")
    assert listed.status_code == 200
    ops = next(row for row in listed.json() if row["name"] == "Ops")
    assert ops["badge_token"] == project_body["badge_token"]
    renamed = await client.patch(f"/v1/projects/{project_body['id']}", json={"name": "Ops West"})
    assert renamed.status_code == 200
    assert renamed.json()["badge_token"] == project_body["badge_token"]
    assert renamed.json()["badge_url"] == project_body["badge_url"]
    followed = await _get_badge(client, project_body["badge_token"], "json")
    assert followed.json() == {"label": "Ops West", "status": "up"}


async def test_monitor_badge_tracks_one_monitor_without_auth(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/monitors", json=_monitor(name="A&B <C>"))
    assert created.status_code == 201
    body = created.json()
    token = body["badge_token"]
    ping_token = body["ping_token"]
    ping_url = body["ping_url"]
    assert ping_url == _ping_url(ping_token)

    async with _open_client() as anon:
        fresh = await _get_badge(anon, token)
        _assert_cache(fresh, "image/svg+xml")
        assert ">up</text>" in fresh.text
        assert 'fill="#4c1"' in fresh.text
        assert "&amp;" in fresh.text
        assert "&lt;C&gt;" in fresh.text
        assert "<C>" not in fresh.text
        _assert_no_ping(fresh, ping_token, ping_url)

        up = await _get_badge(anon, token, "json")
        _assert_cache(up, "application/json")
        assert up.json() == {"label": "A&B <C>", "status": "up"}
        _assert_no_ping(up, ping_token, ping_url)

        await _ping(ping_token, PingKind.SUCCESS)
        still_up = await _get_badge(anon, token, "json")
        assert still_up.json()["status"] == "up"

        paused = await client.post(f"/v1/monitors/{body['id']}/pause")
        assert paused.status_code == 200
        assert paused.json()["status"] == "paused"
        assert paused.json()["badge_token"] == token
        paused_badge = await _get_badge(anon, token, "json")
        assert paused_badge.json()["status"] == "up"

        resumed = await client.post(f"/v1/monitors/{body['id']}/resume")
        assert resumed.status_code == 200
        assert resumed.json()["status"] == "up"
        assert resumed.json()["badge_token"] == token
        await _ping(ping_token, PingKind.FAIL)
        down = await _get_badge(anon, token, "json")
        assert down.json() == {"label": "A&B <C>", "status": "down"}
        shields = await _get_badge(anon, token, "shields")
        _assert_cache(shields, "application/json")
        assert shields.json() == {
            "schemaVersion": 1,
            "label": "A&B <C>",
            "message": "down",
            "color": "red",
        }
        picture = await _get_badge(anon, token, "svg")
        _assert_cache(picture, "image/svg+xml")
        assert ">down</text>" in picture.text
        assert 'fill="#e05d44"' in picture.text
        for response in (down, shields, picture):
            _assert_no_ping(response, ping_token, ping_url)

        missing_route = await anon.get(f"/v1/badge/{token}")
        assert missing_route.status_code == 404


async def test_project_and_tag_badges_go_down_when_any_match_is_down(
    client: AsyncClient,
) -> None:
    await _signup(client)
    project = await client.post("/v1/projects", json={"name": "Billing"})
    other_project = await client.post("/v1/projects", json={"name": "Quiet"})
    assert project.status_code == 201
    assert other_project.status_code == 201
    project_id = project.json()["id"]
    project_token = project.json()["badge_token"]
    quiet_token = other_project.json()["badge_token"]

    first = await client.post(
        "/v1/monitors",
        json=_monitor(name="New job", project_id=project_id, tags=["invoices"]),
    )
    second = await client.post(
        "/v1/monitors",
        json=_monitor(name="Paused job", project_id=project_id, tags=["invoices"]),
    )
    third = await client.post(
        "/v1/monitors",
        json=_monitor(name="Up job", project_id=project_id, tags=["invoices"]),
    )
    outside = await client.post(
        "/v1/monitors",
        json=_monitor(name="Outside", project_id=other_project.json()["id"], tags=["other"]),
    )
    assert [item.status_code for item in (first, second, third, outside)] == [201, 201, 201, 201]
    first_body = first.json()
    second_body = second.json()
    third_body = third.json()
    tag_url = first_body["tag_badges"][0]["badge_url"]
    tag_token = tag_url.rsplit("/", 1)[-1]
    assert second.json()["tag_badges"][0]["badge_url"] == tag_url
    assert third.json()["tag_badges"][0]["badge_url"] == tag_url

    async with _open_client() as anon:
        for badge_token, label in (
            (project_token, "Billing"),
            (tag_token, "invoices"),
            (quiet_token, "Quiet"),
        ):
            body = await _get_badge(anon, badge_token, "json")
            assert body.json() == {"label": label, "status": "up"}

        await client.post(f"/v1/monitors/{second_body['id']}/pause")
        await _ping(third_body["ping_token"], PingKind.SUCCESS)
        for badge_token in (project_token, tag_token, first_body["badge_token"], quiet_token):
            assert (await _get_badge(anon, badge_token, "json")).json()["status"] == "up"

        async with _open_client() as other:
            await _signup(other, name="Bea", email="bea@example.com")
            foreign = await other.post("/v1/monitors", json=_monitor(tags=["invoices"]))
            assert foreign.status_code == 201
            foreign_tag = foreign.json()["tag_badges"][0]["badge_url"].rsplit("/", 1)[-1]
            assert foreign.json()["tag_badges"][0]["badge_url"] != tag_url
            await _ping(foreign.json()["ping_token"], PingKind.FAIL)
            assert (await _get_badge(anon, tag_token, "json")).json()["status"] == "up"
            assert (await _get_badge(anon, foreign_tag, "json")).json() == {
                "label": "invoices",
                "status": "down",
            }

        await _ping(outside.json()["ping_token"], PingKind.FAIL)
        assert (await _get_badge(anon, outside.json()["badge_token"], "json")).json()["status"] == "down"
        assert (await _get_badge(anon, quiet_token, "json")).json()["status"] == "down"
        assert (await _get_badge(anon, project_token, "json")).json()["status"] == "up"
        assert (await _get_badge(anon, tag_token, "json")).json()["status"] == "up"

        await _ping(first_body["ping_token"], PingKind.FAIL)
        assert (await _get_badge(anon, project_token, "shields")).json()["color"] == "red"
        assert (await _get_badge(anon, project_token, "json")).json() == {
            "label": "Billing",
            "status": "down",
        }
        assert (await _get_badge(anon, tag_token, "json")).json() == {
            "label": "invoices",
            "status": "down",
        }
        assert (await _get_badge(anon, third_body["badge_token"], "json")).json()["status"] == "up"
        assert (await _get_badge(anon, second_body["badge_token"], "json")).json()["status"] == "up"


async def test_tag_without_monitors_stays_and_monitor_badge_is_deleted(
    client: AsyncClient,
) -> None:
    await _signup(client)
    created = await client.post("/v1/monitors", json=_monitor(tags=["ledger"]))
    assert created.status_code == 201
    body = created.json()
    monitor_token = body["badge_token"]
    tag_token = body["tag_badges"][0]["badge_url"].rsplit("/", 1)[-1]
    ping_token = body["ping_token"]
    ping_url = body["ping_url"]

    async with _open_client() as anon:
        created_badge = await _get_badge(anon, tag_token, "json")
        assert created_badge.json() == {"label": "ledger", "status": "up"}

        added = await client.patch(
            f"/v1/monitors/{body['id']}",
            json={"tags": ["ledger", "yearly"]},
        )
        assert added.status_code == 200
        assert [item["tag"] for item in added.json()["tag_badges"]] == ["ledger", "yearly"]
        yearly = added.json()["tag_badges"][1]["badge_url"].rsplit("/", 1)[-1]
        assert (await _get_badge(anon, yearly, "json")).json() == {
            "label": "yearly",
            "status": "up",
        }

        removed = await client.patch(f"/v1/monitors/{body['id']}", json={"tags": []})
        assert removed.status_code == 200
        assert removed.json()["tag_badges"] == []
        assert removed.json()["badge_token"] == monitor_token
        for fmt, content_type in (
            ("svg", "image/svg+xml"),
            ("json", "application/json"),
            ("shields", "application/json"),
        ):
            response = await _get_badge(anon, tag_token, fmt)
            _assert_cache(response, content_type)
            _assert_no_ping(response, ping_token, ping_url)
        assert (await _get_badge(anon, tag_token, "json")).json() == {
            "label": "ledger",
            "status": "no monitors",
        }
        shields = await _get_badge(anon, tag_token, "shields")
        assert shields.json() == {
            "schemaVersion": 1,
            "label": "ledger",
            "message": "no monitors",
            "color": "lightgrey",
        }
        picture = await _get_badge(anon, tag_token)
        assert ">no monitors</text>" in picture.text
        assert 'fill="#9f9f9f"' in picture.text
        assert (await _get_badge(anon, yearly, "json")).json()["status"] == "no monitors"

        deleted = await client.delete(f"/v1/monitors/{body['id']}")
        assert deleted.status_code == 204
        gone = await _get_badge(anon, monitor_token)
        assert gone.status_code == 404
        assert gone.json() == {"detail": "Badge not found"}
        assert monitor_token not in gone.text
        left = await _get_badge(anon, tag_token, "json")
        assert left.status_code == 200
        assert left.json()["status"] == "no monitors"


async def test_unknown_token_is_404_and_unknown_format_is_400(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/monitors", json=_monitor())
    assert created.status_code == 201
    token = created.json()["badge_token"]
    wrong = secrets.token_urlsafe(32)
    async with _open_client() as anon:
        missing = await _get_badge(anon, wrong, "json")
        assert missing.status_code == 404
        assert missing.json() == {"detail": "Badge not found"}
        assert wrong not in missing.text

        for fmt in ("png", "SVG", ""):
            response = await _get_badge(anon, token, fmt)
            assert response.status_code == 400
            assert response.json() == {"detail": _BAD_FORMAT}
            assert token not in response.text

        unknown_both = await _get_badge(anon, wrong, "png")
        assert unknown_both.status_code == 400
        assert unknown_both.json() == {"detail": _BAD_FORMAT}


async def test_deleting_a_project_deletes_its_badge(client: AsyncClient) -> None:
    await _signup(client)
    project = await client.post("/v1/projects", json={"name": "Ops"})
    assert project.status_code == 201
    project_id = project.json()["id"]
    project_token = project.json()["badge_token"]
    created = await client.post(
        "/v1/monitors",
        json=_monitor(project_id=project_id),
    )
    assert created.status_code == 201
    monitor_token = created.json()["badge_token"]

    blocked = await client.delete(f"/v1/projects/{project_id}")
    assert blocked.status_code == 400
    assert blocked.json() == {"detail": "Move or delete this project's monitors first"}
    async with _open_client() as anon:
        kept = await _get_badge(anon, project_token, "json")
        assert kept.status_code == 200
        assert kept.json()["label"] == "Ops"
        still = await _get_badge(anon, monitor_token, "json")
        assert still.status_code == 200

    removed = await client.delete(f"/v1/monitors/{created.json()['id']}")
    assert removed.status_code == 204
    deleted = await client.delete(f"/v1/projects/{project_id}")
    assert deleted.status_code == 204
    async with _open_client() as anon:
        gone = await _get_badge(anon, project_token, "json")
        assert gone.status_code == 404
        assert gone.json() == {"detail": "Badge not found"}
        assert project_token not in gone.text
