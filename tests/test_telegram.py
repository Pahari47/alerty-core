"""Telegram bot connect, project-scoped sends, and the legacy bot token path.

Fakes never dial api.telegram.org. Tokens in this file are test values.
"""

from __future__ import annotations

import ast
import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from alertify.auth.errors import InvalidToken
from alertify.auth.tokens import read_user_id
from alertify.channels import deliver_test_alert
from alertify.config import settings
from alertify.db.models.delivery import Channel
from alertify.db.models.monitoring import Monitor, MonitorChannel
from alertify.db.models.plan import Plan
from alertify.db.session import session_factory
from alertify.monitors import channels_for_alert
from alertify.notifications.channels.telegram import send
from alertify.notifications.errors import DeliveryError
from alertify.telegram.client import HttpxTelegramClient, TelegramHttpResult, open_client
from alertify.telegram.runtime import TelegramPoller, register_webhook, start_telegram_bot
from alertify.telegram.token import read_connect_token, sign_connect_token
from alertify.telegram.updates import accept_update, reply_message
from services.api.deps import get_telegram_client
from services.api.main import app
from tests.conftest import _open_client, confirm_signup

UTC = timezone.utc
_PASSWORD = "correct-horse"
_FREE_PLAN_ID = uuid.UUID("b7c1e4a0-6d28-4f5a-9c31-0a8e2f6d4b17")
_PLAN_FIELDS = (
    "max_monitors",
    "min_interval_seconds",
    "history_retention_days",
    "allowed_channels",
)
_BOT_TOKEN = "test-telegram-bot-token"
_BOT_USERNAME = "AlertyNotificationsBot"
_WEBHOOK_SECRET = "test-telegram-webhook-secret"
_LEGACY_TOKEN = "123456:legacy-telegram-token"
_ORIGIN = "http://localhost:3000"
_USER_AGENT = "Alerty (https://alerty.in, 1.0)"
_LINK_LINE = "Please open this link to complete the Alerty integration:"
_TEST_TEXT = "Alerty test alert."
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_SLACK = {"webhook_url": "https://hooks.slack.com/services/T00/B00/secret"}
_URLSAFE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
_WITHOUT_TELEGRAM = [
    "email",
    "slack",
    "webhook",
    "discord",
    "ntfy",
    "pagerduty",
    "msteams",
    "apprise",
]


class FakeTelegram:
    """Records Bot API calls. It never opens a socket."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.status_by_method = {"sendMessage": 200, "getUpdates": 200, "setWebhook": 200}
        self.updates: list[object] = []
        self._served_updates = False
        self.failure_body: object = {"ok": False, "description": "nope"}

    async def post(self, token: str, method: str, payload: dict[str, Any]) -> TelegramHttpResult:
        self.calls.append({"token": token, "method": method, "payload": dict(payload)})
        status = self.status_by_method.get(method, 200)
        if method == "getUpdates":
            if not self._served_updates:
                self._served_updates = True
                body: object = {"ok": True, "result": list(self.updates)}
            else:
                body = {"ok": True, "result": []}
            return TelegramHttpResult(status_code=status, body=body)
        if status != 200:
            return TelegramHttpResult(status_code=status, body=self.failure_body)
        return TelegramHttpResult(status_code=200, body={"ok": True, "result": True})


class _RecordingTransport:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def request(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> Any:
        self.requests.append(
            {"method": method, "url": url, "json": json, "headers": dict(headers or {})}
        )
        return type("Response", (), {"status_code": 200})()

    async def send_mail(self, **kwargs: Any) -> None:
        raise AssertionError("Telegram does not send mail")


def _message(text: str) -> Any:
    return type("Message", (), {"text": text})()


def _secret_headers(secret: str | None = _WEBHOOK_SECRET) -> dict[str, str]:
    if secret is None:
        return {}
    return {"X-Telegram-Bot-Api-Secret-Token": secret}


def _group_message(
    text: str,
    *,
    chat_id: int = -100123,
    title: str = "Ops alerts",
    thread: int | None = None,
    topic: str | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "text": text,
        "chat": {"id": chat_id, "type": "supergroup", "title": title},
    }
    if thread is not None:
        message["message_thread_id"] = thread
    if topic is not None:
        message["reply_to_message"] = {"forum_topic_created": {"name": topic}}
    return message


def _connect_token(text: str) -> str:
    lines = text.split("\n")
    assert lines[0] == _LINK_LINE
    assert lines[2] == "It stays valid for 24 hours."
    assert len(lines) == 3
    prefix = f"{_ORIGIN}/channels/telegram?connect="
    assert lines[1].startswith(prefix)
    token = lines[1].removeprefix(prefix)
    assert token
    assert token.count(".") == 1
    assert all(part and set(part) <= _URLSAFE for part in token.split("."))
    return token


@pytest.fixture(autouse=True)
def _telegram_settings() -> Iterator[None]:
    """Use fake bot settings so a developer .env token is never sent or logged."""
    saved = (
        settings.telegram_bot_token,
        settings.telegram_bot_username,
        settings.telegram_webhook_secret,
        settings.telegram_webhook_url,
        settings.frontend_origin,
    )
    settings.telegram_bot_token = _BOT_TOKEN
    settings.telegram_bot_username = _BOT_USERNAME
    settings.telegram_webhook_secret = _WEBHOOK_SECRET
    settings.telegram_webhook_url = ""
    settings.frontend_origin = _ORIGIN
    yield
    (
        settings.telegram_bot_token,
        settings.telegram_bot_username,
        settings.telegram_webhook_secret,
        settings.telegram_webhook_url,
        settings.frontend_origin,
    ) = saved


@pytest.fixture(autouse=True)
def telegram_api() -> Iterator[FakeTelegram]:
    fake = FakeTelegram()
    app.dependency_overrides[get_telegram_client] = lambda: fake
    yield fake


async def _signup(client: AsyncClient, email: str = "ada@example.com") -> None:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    await confirm_signup(client, email)


async def _count_channels() -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(Channel)) or 0)


async def _plan_values() -> dict[str, object]:
    async with session_factory() as session:
        plan = await session.get(Plan, _FREE_PLAN_ID)
        assert plan is not None
        values: dict[str, object] = {}
        for name in _PLAN_FIELDS:
            value = getattr(plan, name)
            if name == "allowed_channels":
                value = list(value)
            values[name] = value
        return values


async def _write_plan(**fields: object) -> None:
    async with session_factory() as session:
        plan = await session.get(Plan, _FREE_PLAN_ID)
        assert plan is not None
        for name, value in fields.items():
            setattr(plan, name, value)
        await session.commit()


@asynccontextmanager
async def _changed_plan(**fields: object) -> AsyncIterator[None]:
    original = await _plan_values()
    await _write_plan(**fields)
    try:
        yield
    finally:
        await _write_plan(**original)


def _assert_secrets_absent(text: str, *extra: str) -> None:
    assert _BOT_TOKEN not in text
    assert _WEBHOOK_SECRET not in text
    for value in extra:
        assert value not in text


async def test_start_replies_with_a_link_and_other_commands_do_not(
    client: AsyncClient,
    telegram_api: FakeTelegram,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ignored = [
        {"update_id": 1, "message": _group_message("/help")},
        {"update_id": 2, "message": _group_message("hello /start")},
        {"update_id": 3, "message": _group_message("/start@OtherBot")},
        {"update_id": 4, "message": {"chat": {"id": 1, "type": "private"}}},
    ]
    with caplog.at_level(logging.DEBUG):
        for update in ignored:
            response = await client.post(
                "/v1/telegram/webhook",
                json=update,
                headers=_secret_headers(),
            )
            assert response.status_code == 200
        mismatch = await client.post(
            "/v1/telegram/webhook",
            json={"update_id": 5, "message": _group_message("/start")},
            headers=_secret_headers("not-the-secret"),
        )
        missing = await client.post(
            "/v1/telegram/webhook",
            json={"update_id": 6, "message": _group_message("/start")},
        )
    assert mismatch.status_code == 401
    assert missing.status_code == 401
    assert telegram_api.calls == []
    _assert_secrets_absent(caplog.text)

    started = await client.post(
        "/v1/telegram/webhook",
        json={
            "update_id": 7,
            "message": _group_message(
                "/start@alertynotificationsbot please",
                thread=15,
                topic="Releases",
            ),
        },
        headers=_secret_headers(),
    )
    assert started.status_code == 200
    assert len(telegram_api.calls) == 1
    call = telegram_api.calls[0]
    assert call["token"] == _BOT_TOKEN
    assert call["method"] == "sendMessage"
    assert call["payload"]["chat_id"] == "-100123"
    assert call["payload"]["message_thread_id"] == 15
    token = _connect_token(call["payload"]["text"])
    assert "entities" not in call["payload"]
    assert call["payload"]["link_preview_options"] == {"is_disabled": True}
    claims = read_connect_token(token, secret=settings.auth_secret)
    assert claims is not None
    assert claims.chat_id == "-100123"
    assert claims.chat_type == "supergroup"
    assert claims.chat_title == "Ops alerts · Releases"
    assert claims.message_thread_id == "15"
    with pytest.raises(InvalidToken):
        read_user_id(token, secret=settings.auth_secret)
    _assert_secrets_absent(caplog.text, token)


def test_a_public_origin_is_a_text_link() -> None:
    settings.frontend_origin = "https://alerty.in"
    message = reply_message("abc.def")
    url = "https://alerty.in/channels/telegram?connect=abc.def"
    assert message["entities"] == [
        {
            "type": "text_link",
            "offset": len(_LINK_LINE) + 1,
            "length": len(url),
            "url": url,
        }
    ]
    assert message["text"].split("\n")[1] == url


async def test_a_rejected_link_is_sent_as_plain_text() -> None:
    class _RejectLink:
        def __init__(self) -> None:
            self.payloads: list[dict[str, Any]] = []

        async def post(self, token: str, method: str, payload: dict[str, Any]) -> TelegramHttpResult:
            self.payloads.append(payload)
            if "entities" in payload:
                return TelegramHttpResult(
                    status_code=400,
                    body={"ok": False, "description": "Wrong HTTP URL"},
                )
            return TelegramHttpResult(status_code=200, body={"ok": True, "result": True})

    settings.frontend_origin = "https://alerty.in"
    client = _RejectLink()
    await accept_update({"message": _group_message("/start")}, client)
    assert "entities" in client.payloads[0]
    assert "entities" not in client.payloads[1]
    assert client.payloads[1]["text"] == client.payloads[0]["text"]


async def test_channel_post_private_chat_and_a_blank_title(
    client: AsyncClient,
    telegram_api: FakeTelegram,
) -> None:
    channel_post = await client.post(
        "/v1/telegram/webhook",
        json={
            "update_id": 1,
            "channel_post": _group_message("/start", chat_id=-100555, title="  "),
        },
        headers=_secret_headers(),
    )
    assert channel_post.status_code == 200
    token = _connect_token(telegram_api.calls[0]["payload"]["text"])
    claims = read_connect_token(token, secret=settings.auth_secret)
    assert claims is not None
    assert claims.chat_title == "Telegram"
    assert claims.chat_id == "-100555"
    assert "message_thread_id" not in telegram_api.calls[0]["payload"]

    private = await client.post(
        "/v1/telegram/webhook",
        json={
            "update_id": 2,
            "message": {
                "text": "/start",
                "chat": {
                    "id": 42,
                    "type": "private",
                    "first_name": "Ada",
                    "last_name": "Lovelace",
                    "username": "ada",
                },
            },
        },
        headers=_secret_headers(),
    )
    assert private.status_code == 200
    private_token = _connect_token(telegram_api.calls[1]["payload"]["text"])
    private_claims = read_connect_token(private_token, secret=settings.auth_secret)
    assert private_claims is not None
    assert private_claims.chat_title == "Ada Lovelace"
    assert private_claims.chat_type == "private"
    assert private_claims.message_thread_id is None


async def test_a_failed_reply_is_retried_and_a_missing_server_secret_is_rejected(
    client: AsyncClient,
    telegram_api: FakeTelegram,
) -> None:
    telegram_api.status_by_method["sendMessage"] = 500
    failed = await client.post(
        "/v1/telegram/webhook",
        json={"update_id": 1, "message": _group_message("/start")},
        headers=_secret_headers(),
    )
    assert failed.status_code == 500
    assert failed.json()["detail"] == "Telegram reply failed"
    assert len(telegram_api.calls) == 1

    settings.telegram_webhook_secret = ""
    rejected = await client.post(
        "/v1/telegram/webhook",
        json={"update_id": 2, "message": _group_message("/start")},
        headers=_secret_headers(""),
    )
    assert rejected.status_code == 401
    assert len(telegram_api.calls) == 1


async def test_bot_username_and_pending_chat_require_a_session(
    client: AsyncClient,
    telegram_api: FakeTelegram,
) -> None:
    anon = _open_client()
    logged_out = await anon.get("/v1/telegram/bot")
    assert logged_out.status_code == 401
    await anon.aclose()

    await _signup(client)
    username = await client.get("/v1/telegram/bot")
    assert username.status_code == 200
    assert username.json() == {"username": "AlertyNotificationsBot"}

    settings.telegram_bot_username = "@AlertyNotificationsBot"
    prefixed = await client.get("/v1/telegram/bot")
    assert prefixed.json() == {"username": "AlertyNotificationsBot"}

    settings.telegram_bot_token = ""
    missing = await client.get("/v1/telegram/bot")
    assert missing.status_code == 400
    assert missing.json() == {"detail": "Telegram is not configured"}
    settings.telegram_bot_token = _BOT_TOKEN
    settings.telegram_bot_username = "   "
    blank = await client.get("/v1/telegram/bot")
    assert blank.status_code == 400
    assert blank.json() == {"detail": "Telegram is not configured"}

    expired = sign_connect_token(
        chat_id="-100123",
        chat_type="supergroup",
        chat_title="Ops alerts",
        message_thread_id=None,
        secret=settings.auth_secret,
        now=datetime.now(UTC) - timedelta(hours=25),
    )
    settings.telegram_bot_username = _BOT_USERNAME
    pending = await client.get("/v1/telegram/pending", params={"token": expired})
    assert pending.status_code == 400
    assert pending.json() == {"detail": "This Telegram link has expired."}
    assert await _count_channels() == 1


async def test_connect_adds_the_chat_to_one_project(
    client: AsyncClient,
    telegram_api: FakeTelegram,
) -> None:
    await _signup(client)
    billing = await client.post("/v1/projects", json={"name": "Billing"})
    ops = await client.post("/v1/projects", json={"name": "Ops"})
    assert billing.status_code == 201
    assert ops.status_code == 201
    billing_id = billing.json()["id"]
    ops_id = ops.json()["id"]
    slack = await client.post(
        "/v1/channels",
        json={"name": "Slack", "type": "slack", "config": _SLACK},
    )
    assert slack.status_code == 201
    slack_id = slack.json()["id"]

    async def monitor(name: str, project_id: str) -> str:
        created = await client.post(
            "/v1/monitors",
            json={
                "name": name,
                "grace_period_seconds": 300,
                "schedule": _INTERVAL,
                "project_id": project_id,
            },
        )
        assert created.status_code == 201
        return created.json()["id"]

    billing_custom = await monitor("Billing custom", billing_id)
    billing_default = await monitor("Billing default", billing_id)
    ops_custom = await monitor("Ops custom", ops_id)
    ops_default = await monitor("Ops default", ops_id)
    replaced = await client.put(
        f"/v1/monitors/{billing_custom}/channels",
        json={"channel_ids": [slack_id]},
    )
    ops_replaced = await client.put(
        f"/v1/monitors/{ops_custom}/channels",
        json={"channel_ids": [slack_id]},
    )
    assert replaced.status_code == 200
    assert ops_replaced.status_code == 200
    assert replaced.json()["channels_customized"] is True

    started = await client.post(
        "/v1/telegram/webhook",
        json={
            "update_id": 1,
            "message": _group_message("/start", thread=15, topic="Releases"),
        },
        headers=_secret_headers(),
    )
    assert started.status_code == 200
    token = _connect_token(telegram_api.calls[0]["payload"]["text"])
    pending = await client.get("/v1/telegram/pending", params={"token": token})
    assert pending.status_code == 200
    assert pending.json() == {
        "chat_title": "Ops alerts · Releases",
        "chat_type": "supergroup",
        "message_thread_id": "15",
    }

    expired = sign_connect_token(
        chat_id="-100123",
        chat_type="supergroup",
        chat_title="Ops alerts",
        message_thread_id="15",
        secret=settings.auth_secret,
        now=datetime.now(UTC) - timedelta(hours=25),
    )
    before = await _count_channels()
    rejected = await client.post(
        "/v1/telegram/connect",
        json={"token": expired, "project_id": billing_id},
    )
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "This Telegram link has expired."}
    assert await _count_channels() == before

    async with _open_client() as other:
        await _signup(other, "other@example.com")
        other_project = await other.post("/v1/projects", json={"name": "Other"})
        assert other_project.status_code == 201
        other_id = other_project.json()["id"]
    def _chat_token() -> str:
        return sign_connect_token(
            chat_id="-100123",
            chat_type="supergroup",
            chat_title="Ops alerts · Releases",
            message_thread_id="15",
            secret=settings.auth_secret,
        )

    foreign = await client.post(
        "/v1/telegram/connect",
        json={"token": token, "project_id": other_id},
    )
    assert foreign.status_code == 400
    assert foreign.json() == {"detail": "Project is not in this workspace."}
    assert await _count_channels() == before + 1

    blank = await client.post(
        "/v1/telegram/connect",
        json={"token": _chat_token(), "project_id": billing_id, "name": "   "},
    )
    assert blank.status_code == 400
    assert blank.json() == {"detail": "Name must be between 1 and 200 characters."}
    assert await _count_channels() == before + 1

    async with _changed_plan(allowed_channels=_WITHOUT_TELEGRAM):
        limited = await client.post(
            "/v1/telegram/connect",
            json={"token": _chat_token(), "project_id": billing_id, "name": "Billing chat"},
        )
    assert limited.status_code == 400
    assert limited.json() == {"detail": "Plan does not allow telegram channels."}
    assert await _count_channels() == before + 1

    created = await client.post(
        "/v1/telegram/connect",
        json={"token": _chat_token(), "project_id": billing_id, "name": "  Billing chat  "},
    )
    assert created.status_code == 201
    body = created.json()
    assert body["name"] == "Billing chat"
    assert body["type"] == "telegram"
    assert body["enabled"] is True
    assert body["alert_mode"] == "down_and_recovery"
    assert body["config"] == {
        "chat_id": "-100123",
        "chat_title": "Ops alerts · Releases",
        "chat_type": "supergroup",
        "project_id": billing_id,
        "message_thread_id": "15",
    }
    assert "bot_token" not in body["config"]
    channel_id = body["id"]

    billing_row = await client.get(f"/v1/monitors/{billing_custom}")
    ops_row = await client.get(f"/v1/monitors/{ops_custom}")
    default_row = await client.get(f"/v1/monitors/{billing_default}")
    assert billing_row.json()["channels_customized"] is True
    assert set(billing_row.json()["channel_ids"]) == {slack_id, channel_id}
    assert ops_row.json()["channel_ids"] == [slack_id]
    assert ops_row.json()["channels_customized"] is True
    assert default_row.json()["channels_customized"] is False
    assert default_row.json()["channel_ids"] == []

    async with session_factory() as session:
        monitor = await session.get(Monitor, uuid.UUID(billing_default))
        assert monitor is not None
        workspace_id = monitor.workspace_id
        billing_alerts = await channels_for_alert(session, workspace_id, uuid.UUID(billing_default))
        ops_alerts = await channels_for_alert(session, workspace_id, uuid.UUID(ops_default))
        rows = (
            await session.scalars(
                select(MonitorChannel).where(MonitorChannel.channel_id == uuid.UUID(channel_id))
            )
        ).all()
    assert {item.id for item in billing_alerts} >= {uuid.UUID(slack_id), uuid.UUID(channel_id)}
    assert uuid.UUID(channel_id) not in {item.id for item in ops_alerts}
    assert {row.monitor_id for row in rows} == {uuid.UUID(billing_custom)}
    assert {row.workspace_id for row in rows} == {workspace_id}


async def test_omitted_name_uses_the_chat_title_and_a_topic_is_optional(
    client: AsyncClient,
    telegram_api: FakeTelegram,
) -> None:
    await _signup(client, "plain@example.com")
    project = await client.post("/v1/projects", json={"name": "Plain"})
    assert project.status_code == 201
    started = await client.post(
        "/v1/telegram/webhook",
        json={"update_id": 1, "message": _group_message("/start@AlertyNotificationsBot")},
        headers=_secret_headers(),
    )
    assert started.status_code == 200
    assert "message_thread_id" not in telegram_api.calls[0]["payload"]
    token = _connect_token(telegram_api.calls[0]["payload"]["text"])
    created = await client.post(
        "/v1/telegram/connect",
        json={"token": token, "project_id": project.json()["id"]},
    )
    assert created.status_code == 201
    assert created.json()["name"] == "Ops alerts"
    assert created.json()["config"] == {
        "chat_id": "-100123",
        "chat_title": "Ops alerts",
        "chat_type": "supergroup",
        "project_id": project.json()["id"],
    }


async def test_legacy_create_stores_only_the_token_and_chat(
    client: AsyncClient,
) -> None:
    await _signup(client, "legacy@example.com")
    created = await client.post(
        "/v1/channels",
        json={
            "name": "Legacy",
            "type": "telegram",
            "config": {"bot_token": f"  {_LEGACY_TOKEN}  ", "chat_id": " 42 ", "note": "drop"},
        },
    )
    assert created.status_code == 201
    assert created.json()["config"] == {"bot_token": _LEGACY_TOKEN, "chat_id": "42"}
    both = await client.post(
        "/v1/channels",
        json={
            "name": "Both",
            "type": "telegram",
            "config": {
                "bot_token": _LEGACY_TOKEN,
                "chat_id": "42",
                "project_id": str(uuid.uuid4()),
            },
        },
    )
    assert both.status_code == 400
    assert both.json() == {"detail": "Invalid channel config"}
    assert await _count_channels() == 2


async def test_connected_send_uses_the_process_token_and_topic(
    caplog: pytest.LogCaptureFixture,
) -> None:
    project_id = str(uuid.uuid4())
    channel = Channel(
        workspace_id=uuid.uuid4(),
        name="Ops",
        type="telegram",
        config={
            "chat_id": "-1001",
            "chat_title": "Ops",
            "chat_type": "supergroup",
            "project_id": project_id,
            "message_thread_id": "15",
        },
        enabled=True,
    )
    transport = _RecordingTransport()
    with caplog.at_level(logging.DEBUG):
        await send(_message("x" * 5000), channel, transport)
    assert len(transport.requests) == 1
    request = transport.requests[0]
    assert request["url"] == f"https://api.telegram.org/bot{_BOT_TOKEN}/sendMessage"
    assert request["json"] == {
        "chat_id": "-1001",
        "text": "x" * 4096,
        "message_thread_id": 15,
    }
    _assert_secrets_absent(caplog.text)

    legacy = Channel(
        workspace_id=uuid.uuid4(),
        name="Legacy",
        type="telegram",
        config={"bot_token": _LEGACY_TOKEN, "chat_id": "42"},
        enabled=True,
    )
    await send(_message(_TEST_TEXT), legacy, transport)
    assert transport.requests[1]["url"] == f"https://api.telegram.org/bot{_LEGACY_TOKEN}/sendMessage"
    assert transport.requests[1]["json"] == {"chat_id": "42", "text": _TEST_TEXT}

    transport.requests.clear()
    settings.telegram_bot_token = "   "
    with pytest.raises(DeliveryError) as missing:
        await send(_message(_TEST_TEXT), channel, transport)
    assert str(missing.value) == "Telegram is not configured"
    assert missing.value.retryable is False
    assert transport.requests == []
    settings.telegram_bot_token = _BOT_TOKEN

    both = Channel(
        workspace_id=uuid.uuid4(),
        name="Both",
        type="telegram",
        config={
            "bot_token": _LEGACY_TOKEN,
            "chat_id": "42",
            "project_id": project_id,
        },
        enabled=True,
    )
    with pytest.raises(DeliveryError) as invalid:
        await send(_message(_TEST_TEXT), both, transport)
    assert str(invalid.value) == "Invalid channel config"
    assert invalid.value.retryable is False
    assert transport.requests == []

    await deliver_test_alert(channel, transport)
    assert transport.requests[0]["json"]["text"] == _TEST_TEXT
    assert transport.requests[0]["json"]["message_thread_id"] == 15


async def test_http_client_does_not_log_the_token_or_the_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"location": "https://example.test/next"})

    def factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

    client = HttpxTelegramClient(factory)
    with caplog.at_level(logging.DEBUG):
        result = await client.post(
            _BOT_TOKEN,
            "setWebhook",
            {
                "url": "https://alerty.example/v1/telegram/webhook",
                "secret_token": _WEBHOOK_SECRET,
                "allowed_updates": ["message", "channel_post"],
            },
        )
    assert result.status_code == 302
    assert seen[0].headers["user-agent"] == _USER_AGENT
    assert f"/bot{_BOT_TOKEN}/setWebhook" in str(seen[0].url)
    _assert_secrets_absent(caplog.text)
    assert "api.telegram.org" not in caplog.text
    async with open_client() as raw:
        assert raw.follow_redirects is False
        assert raw.timeout == httpx.Timeout(10.0)
    assert _BOT_TOKEN not in repr(settings)
    assert _WEBHOOK_SECRET not in repr(settings)


async def test_webhook_registration_and_polling_stay_on_the_api(
    telegram_api: FakeTelegram,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings.telegram_webhook_url = "https://alerty.example/v1/telegram/webhook"
    telegram_api.failure_body = {"ok": False, "description": _WEBHOOK_SECRET + _BOT_TOKEN}
    telegram_api.status_by_method["setWebhook"] = 500
    with caplog.at_level(logging.DEBUG):
        await register_webhook(telegram_api)
    assert [call["method"] for call in telegram_api.calls] == ["setWebhook"]
    assert caplog.text.count("Telegram webhook registration failed") == 1
    _assert_secrets_absent(caplog.text)
    poller = await start_telegram_bot(telegram_api)
    assert poller is None
    assert [call["method"] for call in telegram_api.calls] == ["setWebhook", "setWebhook"]

    telegram_api.status_by_method["setWebhook"] = 200
    telegram_api.calls.clear()
    await register_webhook(telegram_api)
    payload = telegram_api.calls[0]["payload"]
    assert payload["url"] == "https://alerty.example/v1/telegram/webhook"
    assert payload["secret_token"] == _WEBHOOK_SECRET
    assert payload["allowed_updates"] == ["message", "channel_post"]
    assert telegram_api.calls[0]["token"] == _BOT_TOKEN

    settings.telegram_webhook_url = ""
    telegram_api.calls.clear()
    started = await start_telegram_bot(telegram_api)
    assert started is not None
    await started.stop()
    assert telegram_api.calls[0]["method"] == "deleteWebhook"
    assert telegram_api.calls[0]["payload"] == {"drop_pending_updates": False}
    assert telegram_api.calls[0]["token"] == _BOT_TOKEN

    telegram_api.calls.clear()
    telegram_api._served_updates = False
    telegram_api.updates = [
        {"update_id": 7, "message": _group_message("/help")},
        {"update_id": 8, "message": _group_message("/start", thread=4)},
    ]
    runner = TelegramPoller(telegram_api)
    assert await runner.poll_once() is False
    assert runner._offset == 9
    methods = [call["method"] for call in telegram_api.calls]
    assert methods == ["getUpdates", "sendMessage"]
    assert telegram_api.calls[0]["payload"]["timeout"] == 1
    assert telegram_api.calls[0]["payload"]["allowed_updates"] == ["message", "channel_post"]
    assert "offset" not in telegram_api.calls[0]["payload"]
    assert telegram_api.calls[1]["payload"]["message_thread_id"] == 4
    await runner.poll_once()
    assert telegram_api.calls[2]["method"] == "getUpdates"
    assert telegram_api.calls[2]["payload"]["offset"] == 9

    telegram_api.calls.clear()
    telegram_api._served_updates = False
    telegram_api.updates = [{"update_id": 11, "message": _group_message("/start")}]
    telegram_api.status_by_method["sendMessage"] = 500
    stuck = TelegramPoller(telegram_api)
    assert await stuck.poll_once() is True
    assert stuck._offset is None

    root = Path(__file__).resolve().parents[1]
    for relative in ("services/worker/main.py", "services/forwarder/main.py"):
        source = (root / relative).read_text()
        assert "getUpdates" not in source
        assert "start_telegram_bot" not in source


def test_the_sender_does_not_import_the_connect_package() -> None:
    source = Path(__file__).resolve().parents[1] / "alertify/notifications/channels/telegram.py"
    tree = ast.parse(source.read_text())
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    assert not any(
        name == "alertify.telegram" or name.startswith("alertify.telegram.") for name in modules
    )
