"""Channel create, edit, delete, and the immediate test alert."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from alertify.channels import deliver_test_alert
from alertify.config import settings
from alertify.db.models.delivery import Channel, Event, Notification
from alertify.db.session import session_factory
from alertify.notifications import DeliveryError
from services.api.main import app
from services.api.routers.channels import get_test_sender
from tests.conftest import _open_client, confirm_signup

UTC = timezone.utc
_PASSWORD = "correct-horse"
_KEYS = {
    "id",
    "name",
    "type",
    "config",
    "enabled",
    "alert_mode",
    "created_at",
    "updated_at",
}
_DOWN_AND_RECOVERY = "down_and_recovery"
_DOWN_ONLY = "down_only"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_SLACK_URL = "https://hooks.slack.com/services/T00/B00/secret"
_DISCORD_URL = "https://discord.com/api/webhooks/111/secret-discord-token"
_TOKEN = "123456:ABC"
_WEBHOOK_URL = "https://ops.example.com/hooks/alertify"
_SECRET = "top-secret"
_TEST_TEXT = "Alerty test alert."


def _monitor() -> dict[str, object]:
    return {
        "name": "Nightly backup",
        "grace_period_seconds": 300,
        "schedule": _INTERVAL,
    }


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


async def _load(channel_id: uuid.UUID) -> dict[str, object] | None:
    async with session_factory() as session:
        channel = await session.get(Channel, channel_id)
        if channel is None:
            return None
        return {
            "name": channel.name,
            "type": channel.type,
            "config": dict(channel.config),
            "enabled": channel.enabled,
            "alert_mode": channel.alert_mode,
        }


async def _updated_at(channel_id: uuid.UUID) -> datetime:
    async with session_factory() as session:
        channel = await session.get(Channel, channel_id)
        assert channel is not None
        return channel.updated_at


async def _set_created_at(channel_id: uuid.UUID, when: datetime) -> None:
    async with session_factory() as session:
        channel = await session.get(Channel, channel_id)
        assert channel is not None
        channel.created_at = when
        await session.commit()


class _FakeTransport:
    """Records channel calls. It never dials out."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.emails: list[dict[str, Any]] = []

    async def request(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> Any:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "json": json,
                "headers": dict(headers or {}),
            }
        )
        return type("Response", (), {"status_code": 200})()

    async def send_mail(self, **kwargs: Any) -> None:
        self.emails.append(kwargs)


def _unsaved(channel_type: str, config: dict[str, Any], *, enabled: bool = True) -> Channel:
    return Channel(
        workspace_id=uuid.uuid4(),
        name="Alerts",
        type=channel_type,
        config=config,
        enabled=enabled,
    )


async def test_create_each_channel_type_and_reject_invalid_config(client: AsyncClient) -> None:
    await _signup(client)
    invalid = [
        {"name": "Email", "type": "email", "config": {}},
        {"name": "Email", "type": "email", "config": {"to": "not-an-email"}},
        {"name": "Slack", "type": "slack", "config": {"webhook_url": "http://hooks.slack.com/x"}},
        {"name": "Slack", "type": "slack", "config": {"webhook_url": "https://"}},
        {
            "name": "Discord",
            "type": "discord",
            "config": {"webhook_url": "http://discord.com/api/webhooks/1/secret"},
        },
        {"name": "Discord", "type": "discord", "config": {"webhook_url": "https://"}},
        {
            "name": "Telegram",
            "type": "telegram",
            "config": {"bot_token": "   ", "chat_id": "42"},
        },
        {
            "name": "Telegram",
            "type": "telegram",
            "config": {"bot_token": _TOKEN, "chat_id": ""},
        },
        {"name": "Hook", "type": "webhook", "config": {"url": "ftp://ops.example.com/hook"}},
        {
            "name": "Hook",
            "type": "webhook",
            "config": {"url": _WEBHOOK_URL, "secret": 1},
        },
    ]
    for payload in invalid:
        response = await client.post("/v1/channels", json=payload)
        assert response.status_code == 400, payload
        assert response.json() == {"detail": "Invalid channel config"}
    blank = await client.post(
        "/v1/channels",
        json={"name": "   ", "type": "email", "config": {"to": "ada@example.com"}},
    )
    assert blank.status_code == 400
    assert blank.json() == {"detail": "Name must be between 1 and 200 characters."}
    unknown = await client.post(
        "/v1/channels",
        json={"name": "Sms", "type": "sms", "config": {}},
    )
    assert unknown.status_code == 400
    assert unknown.json() == {"detail": "Invalid channel type"}
    missing = await client.post("/v1/channels", json={"name": "Email", "type": "email"})
    bad_flag = await client.post(
        "/v1/channels",
        json={
            "name": "Email",
            "type": "email",
            "config": {"to": "ada@example.com"},
            "enabled": "yes",
        },
    )
    assert missing.status_code == 422
    assert bad_flag.status_code == 422
    assert await _count(Channel) == 1

    specs = [
        (
            "Ops email",
            "email",
            {"to": "ada@example.com", "note": "drop me"},
            {"to": "ada@example.com"},
            True,
        ),
        (
            "  Ops slack  ",
            "slack",
            {"webhook_url": f"  {_SLACK_URL}  "},
            {"webhook_url": _SLACK_URL},
            True,
        ),
        (
            "  Ops discord  ",
            "discord",
            {"webhook_url": f"  {_DISCORD_URL}  ", "note": "drop me"},
            {"webhook_url": _DISCORD_URL},
            True,
        ),
        (
            "Ops telegram",
            "telegram",
            {"bot_token": f"  {_TOKEN}  ", "chat_id": " 42 "},
            {"bot_token": _TOKEN, "chat_id": "42"},
            True,
        ),
        (
            "Ops webhook",
            "webhook",
            {"url": _WEBHOOK_URL, "secret": _SECRET},
            {"url": _WEBHOOK_URL, "secret": _SECRET},
            True,
        ),
        (
            "Ops open",
            "webhook",
            {"url": "http://ops.example.com/hooks/alertify", "secret": ""},
            {"url": "http://ops.example.com/hooks/alertify"},
            False,
        ),
    ]
    created_ids: list[str] = []
    for name, channel_type, config, expected, enabled in specs:
        payload: dict[str, object] = {"name": name, "type": channel_type, "config": config}
        if enabled is False:
            payload["enabled"] = False
        response = await client.post("/v1/channels", json=payload)
        assert response.status_code == 201, name
        body = response.json()
        assert set(body) == _KEYS
        assert body["name"] == name.strip()
        assert body["type"] == channel_type
        assert body["config"] == expected
        assert body["enabled"] is enabled
        assert body["alert_mode"] == _DOWN_AND_RECOVERY
        created_ids.append(body["id"])
        stored = await _load(uuid.UUID(body["id"]))
        assert stored is not None
        assert stored["config"] == expected
        assert stored["enabled"] is enabled
        assert stored["alert_mode"] == _DOWN_AND_RECOVERY

    for index, channel_id in enumerate(created_ids):
        await _set_created_at(
            uuid.UUID(channel_id),
            datetime(2026, 1, index + 1, tzinfo=UTC),
        )
    listed = await client.get("/v1/channels")
    assert listed.status_code == 200
    rows = listed.json()
    assert rows[0]["name"] == "Email"
    assert rows[0]["enabled"] is True
    assert [row["id"] for row in rows[1:]] == list(reversed(created_ids))


async def test_list_patch_and_delete(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post(
        "/v1/channels",
        json={"name": "Ops email", "type": "email", "config": {"to": "ada@example.com"}},
    )
    assert created.status_code == 201
    channel_id = created.json()["id"]
    path = f"/v1/channels/{channel_id}"

    renamed = await client.patch(path, json={"name": "  On call  "})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "On call"
    assert renamed.json()["config"] == {"to": "ada@example.com"}
    assert renamed.json()["enabled"] is True

    reconfigured = await client.patch(path, json={"config": {"to": "bea@example.com"}})
    assert reconfigured.status_code == 200
    assert reconfigured.json()["config"] == {"to": "bea@example.com"}
    assert reconfigured.json()["name"] == "On call"

    disabled = await client.patch(path, json={"enabled": False})
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    assert disabled.json()["config"] == {"to": "bea@example.com"}

    invalid = await client.patch(path, json={"config": {"to": "not-an-email"}})
    assert invalid.status_code == 400
    assert invalid.json() == {"detail": "Invalid channel config"}
    assert (await _load(uuid.UUID(channel_id))) == {
        "name": "On call",
        "type": "email",
        "config": {"to": "bea@example.com"},
        "enabled": False,
        "alert_mode": _DOWN_AND_RECOVERY,
    }

    deleted = await client.delete(path)
    assert deleted.status_code == 204
    remaining = (await client.get("/v1/channels")).json()
    assert [row["name"] for row in remaining] == ["Email"]
    assert remaining[0]["config"] == {"to": "ada@example.com"}
    assert remaining[0]["enabled"] is True
    assert await _load(uuid.UUID(channel_id)) is None
    assert await _count(Channel) == 1


async def test_type_cannot_change(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post(
        "/v1/channels",
        json={"name": "Ops email", "type": "email", "config": {"to": "ada@example.com"}},
    )
    channel_id = created.json()["id"]
    path = f"/v1/channels/{channel_id}"

    changed = await client.patch(path, json={"type": "slack", "name": "Stolen"})
    assert changed.status_code == 400
    assert changed.json() == {"detail": "Channel type cannot be changed."}
    assert (await _load(uuid.UUID(channel_id)))["name"] == "Ops email"
    assert (await _load(uuid.UUID(channel_id)))["type"] == "email"

    kept = await client.patch(path, json={"type": "email", "name": "Renamed"})
    assert kept.status_code == 200
    assert kept.json()["type"] == "email"
    assert kept.json()["name"] == "Renamed"
    assert kept.json()["config"] == {"to": "ada@example.com"}


async def test_other_workspace_channel_is_not_found(client: AsyncClient) -> None:
    await _signup(client)

    async def _unused(channel: Channel) -> None:
        raise AssertionError("sender should not run")

    app.dependency_overrides[get_test_sender] = lambda: _unused
    async with _open_client() as other:
        await _signup(other, name="Bea", email="bea@example.com")
        created = await other.post(
            "/v1/channels",
            json={"name": "Theirs", "type": "email", "config": {"to": "bea@example.com"}},
        )
        assert created.status_code == 201
        channel_id = created.json()["id"]
        renamed = await client.patch(f"/v1/channels/{channel_id}", json={"name": "Stolen"})
        deleted = await client.delete(f"/v1/channels/{channel_id}")
        tested = await client.post(f"/v1/channels/{channel_id}/test")
        for response in (renamed, deleted, tested):
            assert response.status_code == 404
            assert response.json() == {"detail": "Channel not found"}
        still = await other.get("/v1/channels")
        assert [row["name"] for row in still.json()] == ["Theirs", "Email"]
        assert still.json()[1]["config"] == {"to": "bea@example.com"}
        own = (await client.get("/v1/channels")).json()
        assert [row["name"] for row in own] == ["Email"]
        assert own[0]["config"] == {"to": "ada@example.com"}


async def test_test_alert_calls_the_injected_sender(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post(
        "/v1/channels",
        json={"name": "Ops email", "type": "email", "config": {"to": "ada@example.com"}},
    )
    channel_id = uuid.UUID(created.json()["id"])
    disabled = await client.patch(f"/v1/channels/{channel_id}", json={"enabled": False})
    assert disabled.status_code == 200
    monitor = await client.post("/v1/monitors", json=_monitor())
    assert monitor.status_code == 201
    paused = await client.post(f"/v1/monitors/{monitor.json()['id']}/pause")
    assert paused.status_code == 200
    events_before = await _count(Event)
    notes_before = await _count(Notification)
    assert events_before >= 1

    calls: list[uuid.UUID] = []

    async def sender(channel: Channel) -> None:
        calls.append(channel.id)
        assert channel.enabled is False

    app.dependency_overrides[get_test_sender] = lambda: sender
    response = await client.post(f"/v1/channels/{channel_id}/test")
    assert response.status_code == 204
    assert response.content == b""
    assert calls == [channel_id]
    assert await _count(Event) == events_before
    assert await _count(Notification) == notes_before
    stored = await _load(channel_id)
    assert stored is not None
    assert stored["enabled"] is False


async def test_test_alert_missing_channel_is_404(client: AsyncClient) -> None:
    await _signup(client)
    calls: list[uuid.UUID] = []

    async def sender(channel: Channel) -> None:
        calls.append(channel.id)

    app.dependency_overrides[get_test_sender] = lambda: sender
    response = await client.post(f"/v1/channels/{uuid.uuid4()}/test")
    assert response.status_code == 404
    assert response.json() == {"detail": "Channel not found"}
    assert calls == []


async def test_test_alert_maps_delivery_errors(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post(
        "/v1/channels",
        json={"name": "Ops slack", "type": "slack", "config": {"webhook_url": _SLACK_URL}},
    )
    channel_id = uuid.UUID(created.json()["id"])
    events_before = await _count(Event)
    notes_before = await _count(Notification)

    async def retryable(channel: Channel) -> None:
        raise DeliveryError("Connection failed", retryable=True)

    async def permanent(channel: Channel) -> None:
        raise DeliveryError("HTTP 400", retryable=False)

    app.dependency_overrides[get_test_sender] = lambda: retryable
    failed = await client.post(f"/v1/channels/{channel_id}/test")
    assert failed.status_code == 502
    assert failed.json() == {"detail": "Connection failed"}

    app.dependency_overrides[get_test_sender] = lambda: permanent
    rejected = await client.post(f"/v1/channels/{channel_id}/test")
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "HTTP 400"}

    assert await _count(Event) == events_before
    assert await _count(Notification) == notes_before
    stored = await _load(channel_id)
    assert stored is not None
    assert stored["enabled"] is True
    assert stored["config"] == {"webhook_url": _SLACK_URL}


async def test_channels_require_a_session() -> None:
    async with _open_client() as anon:
        response = await anon.get("/v1/channels")
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}


async def test_deliver_test_alert_sends_the_fixed_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", 2525)
    monkeypatch.setattr(settings, "smtp_username", "mailer")
    monkeypatch.setattr(settings, "smtp_password", "smtp-secret")
    monkeypatch.setattr(settings, "smtp_from", "alerts@example.com")
    monkeypatch.setattr(settings, "smtp_starttls", True)

    email_transport = _FakeTransport()
    await deliver_test_alert(
        _unsaved("email", {"to": "ada@example.com"}),
        email_transport,
    )
    assert email_transport.requests == []
    assert email_transport.emails[0]["subject"] == _TEST_TEXT
    assert email_transport.emails[0]["body"] == _TEST_TEXT
    assert email_transport.emails[0]["html"] is None
    assert email_transport.emails[0]["recipient"] == "ada@example.com"
    assert "smtp-secret" not in email_transport.emails[0]["subject"]
    assert "smtp-secret" not in email_transport.emails[0]["body"]

    slack = _FakeTransport()
    await deliver_test_alert(
        _unsaved("slack", {"webhook_url": _SLACK_URL}, enabled=False),
        slack,
    )
    assert slack.requests == [
        {
            "method": "POST",
            "url": _SLACK_URL,
            "json": {"text": _TEST_TEXT},
            "headers": {},
        }
    ]

    discord = _FakeTransport()
    await deliver_test_alert(
        _unsaved("discord", {"webhook_url": _DISCORD_URL}, enabled=False),
        discord,
    )
    assert discord.requests == [
        {
            "method": "POST",
            "url": _DISCORD_URL,
            "json": {"content": _TEST_TEXT},
            "headers": {},
        }
    ]

    telegram = _FakeTransport()
    await deliver_test_alert(
        _unsaved("telegram", {"bot_token": _TOKEN, "chat_id": "42"}),
        telegram,
    )
    assert telegram.requests[0]["json"] == {"chat_id": "42", "text": _TEST_TEXT}
    assert telegram.requests[0]["url"] == f"https://api.telegram.org/bot{_TOKEN}/sendMessage"

    hook = _FakeTransport()
    await deliver_test_alert(
        _unsaved("webhook", {"url": _WEBHOOK_URL, "secret": _SECRET}),
        hook,
    )
    assert hook.requests[0]["json"] == {"event": "channel.test", "message": _TEST_TEXT}
    assert hook.requests[0]["headers"] == {"Authorization": f"Bearer {_SECRET}"}

    open_hook = _FakeTransport()
    await deliver_test_alert(
        _unsaved("webhook", {"url": "http://ops.example.com/hooks/alertify", "secret": ""}),
        open_hook,
    )
    assert open_hook.requests[0]["headers"] == {}
    assert open_hook.requests[0]["json"] == {"event": "channel.test", "message": _TEST_TEXT}


async def test_alert_mode_defaults_and_patch_rejects_invalid(client: AsyncClient) -> None:
    await _signup(client, email="mode@example.com")
    created = await client.post(
        "/v1/channels",
        json={"name": "Ops email", "type": "email", "config": {"to": "ada@example.com"}},
    )
    assert created.status_code == 201
    body = created.json()
    assert set(body) == _KEYS
    assert body["alert_mode"] == _DOWN_AND_RECOVERY
    channel_id = uuid.UUID(body["id"])
    path = f"/v1/channels/{channel_id}"
    before = await _count(Channel)

    for payload in (
        {"name": "Nope", "type": "email", "config": {"to": "ada@example.com"}, "alert_mode": None},
        {"name": "Nope", "type": "email", "config": {"to": "ada@example.com"}, "alert_mode": "both"},
        {"name": "Nope", "type": "email", "config": {"to": "ada@example.com"}, "alert_mode": ""},
    ):
        rejected = await client.post("/v1/channels", json=payload)
        assert rejected.status_code == 422, payload
    assert await _count(Channel) == before

    explicit = await client.post(
        "/v1/channels",
        json={
            "name": "Quiet",
            "type": "slack",
            "config": {"webhook_url": _SLACK_URL},
            "alert_mode": _DOWN_ONLY,
        },
    )
    assert explicit.status_code == 201
    assert explicit.json()["alert_mode"] == _DOWN_ONLY
    assert (await _load(uuid.UUID(explicit.json()["id"])))["alert_mode"] == _DOWN_ONLY

    renamed = await client.patch(path, json={"name": "On call"})
    assert renamed.status_code == 200
    assert renamed.json()["alert_mode"] == _DOWN_AND_RECOVERY
    assert renamed.json()["name"] == "On call"
    stored_before = await _load(channel_id)
    assert stored_before is not None
    assert stored_before["alert_mode"] == _DOWN_AND_RECOVERY
    updated_at = await _updated_at(channel_id)

    for payload in ({"alert_mode": None}, {"alert_mode": "weekly"}, {"alert_mode": "DOWN_ONLY"}):
        rejected = await client.patch(path, json=payload)
        assert rejected.status_code == 422, payload
        assert await _load(channel_id) == stored_before
        assert await _updated_at(channel_id) == updated_at

    changed = await client.patch(path, json={"alert_mode": _DOWN_ONLY})
    assert changed.status_code == 200
    assert changed.json()["alert_mode"] == _DOWN_ONLY
    assert changed.json()["type"] == "email"
    assert changed.json()["name"] == "On call"
    assert (await _load(channel_id))["alert_mode"] == _DOWN_ONLY

    stolen = await client.patch(
        path,
        json={"type": "slack", "alert_mode": _DOWN_AND_RECOVERY, "name": "Stolen"},
    )
    assert stolen.status_code == 400
    assert stolen.json() == {"detail": "Channel type cannot be changed."}
    assert await _load(channel_id) == {
        "name": "On call",
        "type": "email",
        "config": {"to": "ada@example.com"},
        "enabled": True,
        "alert_mode": _DOWN_ONLY,
    }

    listed = await client.get("/v1/channels")
    assert listed.status_code == 200
    by_name = {row["name"]: row["alert_mode"] for row in listed.json()}
    assert by_name == {
        "Quiet": _DOWN_ONLY,
        "On call": _DOWN_ONLY,
        "Email": _DOWN_AND_RECOVERY,
    }

    key = await client.post("/v1/api-keys", json={"name": "Reader", "access": "read"})
    assert key.status_code == 201
    headers = {"Authorization": f"Bearer {key.json()['key']}"}
    async with _open_client() as bearer:
        read_only = await bearer.get("/v1/channels", headers=headers)
    assert read_only.status_code == 200
    assert {row["name"]: row["alert_mode"] for row in read_only.json()} == by_name
    assert "config" in read_only.json()[0]


async def test_test_alert_ignores_down_only(client: AsyncClient) -> None:
    await _signup(client, email="down-only-test@example.com")
    created = await client.post(
        "/v1/channels",
        json={
            "name": "Quiet slack",
            "type": "slack",
            "config": {"webhook_url": _SLACK_URL},
            "alert_mode": _DOWN_ONLY,
        },
    )
    assert created.status_code == 201
    channel_id = uuid.UUID(created.json()["id"])
    events_before = await _count(Event)
    notes_before = await _count(Notification)
    calls: list[uuid.UUID] = []

    async def sender(channel: Channel) -> None:
        calls.append(channel.id)
        assert channel.alert_mode == _DOWN_ONLY
        assert channel.enabled is True

    app.dependency_overrides[get_test_sender] = lambda: sender
    response = await client.post(f"/v1/channels/{channel_id}/test")
    assert response.status_code == 204
    assert response.content == b""
    assert calls == [channel_id]
    assert await _count(Event) == events_before
    assert await _count(Notification) == notes_before
    stored = await _load(channel_id)
    assert stored is not None
    assert stored["enabled"] is True
    assert stored["alert_mode"] == _DOWN_ONLY
    assert stored["config"] == {"webhook_url": _SLACK_URL}
