"""Channel requests and the delivery queue. No live network calls."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from alertify.auth.service import signup
from tests.conftest import disable_default_email_channel
from alertify.channels import delete_channel
from alertify.config import settings
from alertify.db.models.delivery import Channel, Event, Notification, NotificationAttempt
from alertify.db.models.enums import PingKind
from alertify.db.models.monitoring import Incident, Monitor
from alertify.db.session import session_factory
from alertify.monitors import create_monitor, replace_monitor_channels, update_monitor
from alertify.projects import create_project
from alertify.reports.format import format_duration
from alertify.monitors.status import mark_monitor_down, mark_paused, mark_resumed, mark_succeeded
from alertify.pings import record_ping
from alertify.notifications import DeliveryError, deliver_one, enqueue_one, send
from alertify.notifications.mail_html import render_alert_html
from alertify.notifications.message import AlertMessage
from alertify.notifications.transport import HttpxSmtpTransport, error_from_httpx, raise_for_status

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_NOW = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
_LATER = datetime(2026, 3, 13, 16, 0, tzinfo=UTC)
_OCCURRED = datetime(2026, 3, 13, 15, 4, tzinfo=UTC)
_MONITOR_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_WORKSPACE_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
_STAMP = "2026-03-13 15:04:00 UTC"
_DOWN_SUBJECT = "Down: Nightly backup"
_RECOVERED_SUBJECT = "Recovered: Nightly backup"
_DOWN_TEXT = f"{_DOWN_SUBJECT}\nTime: {_STAMP}"
_RECOVERED_TEXT = f"{_RECOVERED_SUBJECT}\nTime: {_STAMP}"
_SLACK_URL = "https://hooks.slack.com/services/T00/B00/secret"
_TELEGRAM_TOKEN = "123456:ABC-DEF"
_WEBHOOK_URL = "https://ops.example.com/hooks/alertify"
_WEBHOOK_SECRET = "top-secret"


class FakeTransport:
    """Records requests and mail. Raises or returns a status, and never dials out."""

    def __init__(self, *, status_code: int = 200, error: Exception | None = None) -> None:
        self.status_code = status_code
        self.error = error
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
        if self.error is not None:
            raise self.error
        return type("Response", (), {"status_code": self.status_code})()

    async def send_mail(self, **kwargs: Any) -> None:
        self.emails.append(kwargs)
        if self.error is not None:
            raise self.error


def _message(
    event_type: str = "monitor.down",
    *,
    body: str | None = None,
    description: str | None = None,
) -> AlertMessage:
    return AlertMessage(
        monitor_name="Nightly backup",
        event_type=event_type,
        occurred_at=_OCCURRED,
        monitor_id=_MONITOR_ID,
        workspace_id=_WORKSPACE_ID,
        body=body,
        description=description,
    )


def _channel(
    channel_type: str,
    config: dict[str, Any],
    *,
    enabled: bool = True,
    name: str = "Alerts",
) -> Channel:
    return Channel(
        workspace_id=_WORKSPACE_ID,
        name=name,
        type=channel_type,
        config=config,
        enabled=enabled,
    )


def test_message_text_includes_the_utc_time() -> None:
    down = _message("monitor.down")
    assert down.sentence == "Nightly backup is down."
    assert down.subject == _DOWN_SUBJECT
    assert down.kind == "down"
    assert down.dedup_key == str(_MONITOR_ID)
    assert down.text == _DOWN_TEXT
    recovered = _message("monitor.recovered")
    assert recovered.sentence == "Nightly backup has recovered."
    assert recovered.subject == _RECOVERED_SUBJECT
    assert recovered.kind == "recovered"
    assert recovered.dedup_key == str(_MONITOR_ID)
    assert recovered.text == _RECOVERED_TEXT
    with pytest.raises(DeliveryError) as caught:
        _ = _message("monitor.paused").text
    assert caught.value.retryable is False
    assert "http" not in str(caught.value)


def test_message_appends_the_body_after_a_blank_line() -> None:
    down = _message(body="disk full")
    assert down.subject == _DOWN_SUBJECT
    assert down.text == f"{_DOWN_TEXT}\n\nLast ping:\ndisk full"
    webhook = down.webhook_body()
    assert webhook["body"] == "disk full"
    assert webhook["event"] == "monitor.down"
    assert set(webhook) == {
        "event",
        "monitor_id",
        "monitor_name",
        "occurred_at",
        "workspace_id",
        "body",
    }
    recovered = _message("monitor.recovered", body="disk full")
    assert recovered.text == f"{_RECOVERED_TEXT}\n\nLast ping:\ndisk full"
    assert "body" not in _message().webhook_body()
    assert "description" not in _message().webhook_body()
    assert "project" not in _message().webhook_body()
    assert "url" not in _message().webhook_body()
    assert "description" not in _message(description="").webhook_body()
    assert _message(description="").text == _DOWN_TEXT


_RUNBOOK = "Nightly backup of the client database"


def test_message_adds_the_runbook_line_before_the_body() -> None:
    down = _message(body="disk full", description=_RUNBOOK)
    assert down.text == f"{_DOWN_TEXT}\nRunbook: {_RUNBOOK}\n\nLast ping:\ndisk full"
    webhook = down.webhook_body()
    assert webhook["description"] == _RUNBOOK
    assert webhook["body"] == "disk full"
    assert webhook["event"] == "monitor.down"
    recovered = _message("monitor.recovered", description=_RUNBOOK)
    assert recovered.text == f"{_RECOVERED_TEXT}\nRunbook: {_RUNBOOK}"
    assert "\n\n" not in recovered.text
    recovered_hook = recovered.webhook_body()
    assert recovered_hook["description"] == _RUNBOOK
    assert "body" not in recovered_hook
    plain = _message(body="disk full")
    assert plain.text == f"{_DOWN_TEXT}\n\nLast ping:\ndisk full"
    assert "Runbook:" not in plain.text
    assert "description" not in plain.webhook_body()


_MONITOR_URL = f"https://alerty.in/monitors/{_MONITOR_ID}"


def test_plain_text_includes_only_the_facts_that_exist() -> None:
    bare = _message()
    assert bare.text == "Down: Nightly backup\nTime: 2026-03-13 15:04:00 UTC"
    assert not bare.text.endswith("\n")

    with_project = _message()
    with_project.project_name = "Client A"
    assert with_project.text == (
        "Down: Nightly backup\n"
        "Project: Client A\n"
        "Time: 2026-03-13 15:04:00 UTC"
    )

    full = AlertMessage(
        monitor_name="Nightly backup",
        event_type="monitor.recovered",
        occurred_at=_OCCURRED,
        monitor_id=_MONITOR_ID,
        workspace_id=_WORKSPACE_ID,
        body="disk full",
        description=_RUNBOOK,
        project_name="Client A",
        monitor_url=_MONITOR_URL,
        down_for="18m",
    )
    assert full.subject == "Recovered: Nightly backup"
    assert full.text == (
        "Recovered: Nightly backup\n"
        "Project: Client A\n"
        "Time: 2026-03-13 15:04:00 UTC\n"
        "Down for: 18m\n"
        f"Runbook: {_RUNBOOK}\n"
        "\n"
        "Last ping:\n"
        "disk full\n"
        "\n"
        f"Open: {_MONITOR_URL}"
    )
    down_with_duration = AlertMessage(
        monitor_name="Nightly backup",
        event_type="monitor.down",
        occurred_at=_OCCURRED,
        monitor_id=_MONITOR_ID,
        workspace_id=_WORKSPACE_ID,
        down_for="18m",
        project_name="",
        monitor_url="",
        body="",
        description="",
    )
    assert down_with_duration.text == _DOWN_TEXT
    assert "Down for:" not in down_with_duration.text
    assert "Project:" not in down_with_duration.text
    assert "Open:" not in down_with_duration.text
    assert "Last ping:" not in down_with_duration.text
    assert "Runbook:" not in down_with_duration.text


def test_webhook_omits_project_and_url_until_they_exist() -> None:
    missing = _message().webhook_body()
    assert "project" not in missing
    assert "url" not in missing
    present = AlertMessage(
        monitor_name="Nightly backup",
        event_type="monitor.down",
        occurred_at=_OCCURRED,
        monitor_id=_MONITOR_ID,
        workspace_id=_WORKSPACE_ID,
        body="disk full",
        description=_RUNBOOK,
        project_name="Client A",
        monitor_url=_MONITOR_URL,
    )
    webhook = present.webhook_body()
    assert webhook["project"] == "Client A"
    assert webhook["url"] == _MONITOR_URL
    assert webhook["body"] == "disk full"
    assert webhook["description"] == _RUNBOOK
    assert "html" not in webhook
    blank = AlertMessage(
        monitor_name="Nightly backup",
        event_type="monitor.down",
        occurred_at=_OCCURRED,
        monitor_id=_MONITOR_ID,
        workspace_id=_WORKSPACE_ID,
        project_name="",
        monitor_url="",
    )
    assert "project" not in blank.webhook_body()
    assert "url" not in blank.webhook_body()


def test_alert_html_escapes_the_name_and_the_ping_body() -> None:
    message = AlertMessage(
        monitor_name="Nightly <backup>",
        event_type="monitor.down",
        occurred_at=_OCCURRED,
        monitor_id=_MONITOR_ID,
        workspace_id=_WORKSPACE_ID,
        body="disk <full> & more",
    )
    html = render_alert_html(message)
    assert "Nightly &lt;backup&gt;" in html
    assert "disk &lt;full&gt; &amp; more" in html
    assert "Nightly <backup>" not in html
    assert "disk <full>" not in html
    assert "<pre " in html
    assert "Missed its ping at 2026-03-13 15:04:00 UTC" in html
    assert "This message was sent by Alerty." in html


async def test_email_channel_passes_the_rendered_html(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", 2525)
    monkeypatch.setattr(settings, "smtp_username", "mailer")
    monkeypatch.setattr(settings, "smtp_password", "smtp-secret")
    monkeypatch.setattr(settings, "smtp_from", "alerts@example.com")
    message = AlertMessage(
        monitor_name="Nightly <backup>",
        event_type="monitor.down",
        occurred_at=_OCCURRED,
        monitor_id=_MONITOR_ID,
        workspace_id=_WORKSPACE_ID,
        body="disk <full>",
        project_name="Client A",
        monitor_url=_MONITOR_URL,
    )
    transport = FakeTransport()
    await send(message, _channel("email", {"to": "ada@example.com"}), transport)
    assert transport.emails[0]["subject"] == "Down: Nightly <backup>"
    assert transport.emails[0]["body"] == message.text
    assert transport.emails[0]["html"] == render_alert_html(message)
    assert "Nightly &lt;backup&gt;" in transport.emails[0]["html"]
    assert "disk &lt;full&gt;" in transport.emails[0]["html"]
    assert "Open monitor" in transport.emails[0]["html"]
    assert "smtp-secret" not in transport.emails[0]["html"]


async def test_deliver_one_fills_project_url_and_recovery_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "frontend_origin", "https://alerty.in/")
    async with session_factory() as session:
        created = await signup(session, "Ada", "facts-alert@example.com", _PASSWORD)
        await disable_default_email_channel(session, created.workspace.id)
        other = await signup(session, "Bea", "facts-other@example.com", _PASSWORD)
        project = await create_project(session, created.workspace.id, "Client A")
        foreign = await create_project(session, other.workspace.id, "Elsewhere")
        monitor = await create_monitor(
            session,
            created.workspace.id,
            name="Nightly backup",
            grace_period_seconds=300,
            project_id=project.id,
            tags=[],
            schedule=_INTERVAL,
            now=_NOW,
            description=_RUNBOOK,
        )
        missing = await create_monitor(
            session,
            created.workspace.id,
            name="Orphan",
            grace_period_seconds=300,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=_NOW,
        )
        missing.project_id = foreign.id
        session.add(
            Channel(
                workspace_id=created.workspace.id,
                name="Mail",
                type="email",
                config={"to": "ada@example.com"},
                enabled=True,
            )
        )
        await mark_monitor_down(session, monitor, _NOW)
        await mark_monitor_down(session, missing, _NOW)
        await session.commit()
        monitor_id = monitor.id
        missing_id = missing.id
        workspace_id = created.workspace.id

    sent: list[AlertMessage] = []

    async def sender(message: AlertMessage, channel: Channel) -> None:
        sent.append(message)

    for _ in range(2):
        async with session_factory() as session:
            assert await enqueue_one(session, _NOW) is not None
            await session.commit()
        async with session_factory() as session:
            assert await deliver_one(session, _NOW, sender=sender) is not None
            await session.commit()

    by_name = {message.monitor_name: message for message in sent}
    owned = by_name["Nightly backup"]
    assert owned.project_name == "Client A"
    assert owned.monitor_url == f"https://alerty.in/monitors/{monitor_id}"
    assert owned.down_for is None
    assert owned.workspace_id == workspace_id
    assert "Project: Client A" in owned.text
    assert owned.webhook_body()["project"] == "Client A"
    assert owned.webhook_body()["url"] == owned.monitor_url
    orphan = by_name["Orphan"]
    assert orphan.project_name is None
    assert "Project:" not in orphan.text
    assert "project" not in orphan.webhook_body()

    async with session_factory() as session:
        stored = await session.get(Monitor, monitor_id)
        other_monitor = await session.get(Monitor, missing_id)
        assert stored is not None and other_monitor is not None
        moment = datetime.now(UTC)
        await mark_succeeded(session, stored, moment)
        await mark_succeeded(session, other_monitor, moment)
        await session.commit()

    async with session_factory() as session:
        owned_event = await session.scalar(
            select(Event).where(
                Event.monitor_id == monitor_id,
                Event.workspace_id == workspace_id,
                Event.type == "monitor.recovered",
            )
        )
        orphan_event = await session.scalar(
            select(Event).where(
                Event.monitor_id == missing_id,
                Event.workspace_id == workspace_id,
                Event.type == "monitor.recovered",
            )
        )
        assert owned_event is not None and orphan_event is not None
        owned_incident = await session.scalar(
            select(Incident).where(
                Incident.monitor_id == monitor_id,
                Incident.workspace_id == workspace_id,
                Incident.resolved_at.is_not(None),
            )
        )
        orphan_incident = await session.scalar(
            select(Incident).where(
                Incident.monitor_id == missing_id,
                Incident.workspace_id == workspace_id,
                Incident.resolved_at.is_not(None),
            )
        )
        assert owned_incident is not None and orphan_incident is not None
        owned_incident.resolved_at = owned_event.created_at
        owned_incident.started_at = owned_event.created_at - timedelta(seconds=1080)
        orphan_incident.resolved_at = orphan_event.created_at - timedelta(minutes=3)
        orphan_incident.started_at = orphan_incident.resolved_at - timedelta(hours=1)
        await session.commit()

    monkeypatch.setattr(settings, "frontend_origin", "   ")
    recovered: list[AlertMessage] = []

    async def recover(message: AlertMessage, channel: Channel) -> None:
        recovered.append(message)

    for _ in range(2):
        async with session_factory() as session:
            assert await enqueue_one(session, datetime.now(UTC)) is not None
            await session.commit()
        async with session_factory() as session:
            assert await deliver_one(session, datetime.now(UTC), sender=recover) is not None
            await session.commit()

    recovered_by_name = {message.monitor_name: message for message in recovered}
    back = recovered_by_name["Nightly backup"]
    assert back.down_for == "18m 0s"
    assert back.down_for == format_duration(1080)
    assert back.project_name == "Client A"
    assert back.monitor_url is None
    assert "Down for: 18m 0s" in back.text
    assert "Open:" not in back.text
    assert "url" not in back.webhook_body()
    assert recovered_by_name["Orphan"].down_for is None
    assert "Down for:" not in recovered_by_name["Orphan"].text


async def test_email_builds_the_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", 2525)
    monkeypatch.setattr(settings, "smtp_username", "mailer")
    monkeypatch.setattr(settings, "smtp_password", "smtp-secret")
    monkeypatch.setattr(settings, "smtp_from", "alerts@example.com")
    monkeypatch.setattr(settings, "smtp_starttls", True)
    transport = FakeTransport()
    await send(_message(), _channel("email", {"to": "ada@example.com"}), transport)
    assert transport.requests == []
    assert transport.emails == [
        {
            "host": "smtp.example.com",
            "port": 2525,
            "username": "mailer",
            "password": "smtp-secret",
            "sender": "alerts@example.com",
            "recipient": "ada@example.com",
            "subject": _DOWN_SUBJECT,
            "body": _DOWN_TEXT,
            "html": render_alert_html(_message()),
            "starttls": True,
        }
    ]

    monkeypatch.setattr(settings, "smtp_starttls", False)
    recovered = FakeTransport()
    await send(
        _message("monitor.recovered"),
        _channel("email", {"to": "ada@example.com"}),
        recovered,
    )
    assert recovered.emails[0]["subject"] == _RECOVERED_SUBJECT
    assert recovered.emails[0]["body"] == _RECOVERED_TEXT
    assert recovered.emails[0]["html"] == render_alert_html(_message("monitor.recovered"))
    assert "Back up at 2026-03-13 15:04:00 UTC" in recovered.emails[0]["html"]
    assert recovered.emails[0]["starttls"] is False


async def test_email_not_configured_is_permanent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "smtp_host", "")
    monkeypatch.setattr(settings, "smtp_from", "")
    monkeypatch.setattr(settings, "smtp_password", "smtp-secret")
    transport = FakeTransport()
    with pytest.raises(DeliveryError) as caught:
        await send(_message(), _channel("email", {"to": "ada@example.com"}), transport)
    assert caught.value.retryable is False
    assert str(caught.value) == "Email is not configured"
    assert "smtp-secret" not in str(caught.value)
    assert transport.emails == []

    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    with pytest.raises(DeliveryError) as missing_from:
        await send(_message(), _channel("email", {"to": "ada@example.com"}), transport)
    assert missing_from.value.retryable is False
    assert transport.emails == []


async def test_slack_posts_text() -> None:
    transport = FakeTransport()
    await send(_message(), _channel("slack", {"webhook_url": _SLACK_URL}), transport)
    assert transport.emails == []
    assert transport.requests == [
        {
            "method": "POST",
            "url": _SLACK_URL,
            "json": {
                "text": _DOWN_SUBJECT,
                "attachments": [
                    {
                        "color": "#C0392B",
                        "blocks": [
                            {
                                "type": "header",
                                "text": {"type": "plain_text", "text": _DOWN_SUBJECT},
                            },
                            {
                                "type": "section",
                                "fields": [
                                    {"type": "mrkdwn", "text": f"*Time:*\n{_STAMP}"},
                                ],
                            },
                        ],
                    }
                ],
            },
            "headers": {},
        }
    ]


async def test_telegram_posts_chat_and_text() -> None:
    transport = FakeTransport()
    await send(
        _message(),
        _channel("telegram", {"bot_token": _TELEGRAM_TOKEN, "chat_id": "42"}),
        transport,
    )
    assert len(transport.requests) == 1
    request = transport.requests[0]
    assert request["method"] == "POST"
    assert request["json"] == {
        "chat_id": "42",
        "text": f"<b>{_DOWN_SUBJECT}</b>\nTime: {_STAMP}",
        "parse_mode": "HTML",
    }
    assert request["headers"] == {}
    assert request["url"] == f"https://api.telegram.org/bot{_TELEGRAM_TOKEN}/sendMessage"

    failed = FakeTransport(status_code=400)
    with pytest.raises(DeliveryError) as caught:
        await send(
            _message(),
            _channel("telegram", {"bot_token": _TELEGRAM_TOKEN, "chat_id": "42"}),
            failed,
        )
    assert caught.value.retryable is False
    assert _TELEGRAM_TOKEN not in str(caught.value)
    assert "api.telegram.org" not in str(caught.value)


async def test_webhook_posts_json_and_bearer_only_with_a_secret() -> None:
    body = {
        "event": "monitor.down",
        "monitor_id": str(_MONITOR_ID),
        "monitor_name": "Nightly backup",
        "occurred_at": "2026-03-13T15:04:00+00:00",
        "workspace_id": str(_WORKSPACE_ID),
    }
    with_secret = FakeTransport()
    await send(
        _message(),
        _channel("webhook", {"url": _WEBHOOK_URL, "secret": _WEBHOOK_SECRET}),
        with_secret,
    )
    assert with_secret.requests == [
        {
            "method": "POST",
            "url": _WEBHOOK_URL,
            "json": body,
            "headers": {"Authorization": f"Bearer {_WEBHOOK_SECRET}"},
        }
    ]

    open_hook = FakeTransport()
    await send(
        _message(),
        _channel("webhook", {"url": "http://ops.example.com/hooks/alertify"}),
        open_hook,
    )
    assert open_hook.requests[0]["headers"] == {}
    assert open_hook.requests[0]["url"] == "http://ops.example.com/hooks/alertify"
    assert open_hook.requests[0]["json"] == body

    blank_secret = FakeTransport()
    await send(
        _message(),
        _channel("webhook", {"url": _WEBHOOK_URL, "secret": ""}),
        blank_secret,
    )
    assert blank_secret.requests[0]["headers"] == {}


@pytest.mark.parametrize(
    ("channel_type", "config"),
    [
        ("email", {}),
        ("email", {"to": "not-an-email"}),
        ("slack", {}),
        ("slack", {"webhook_url": "http://hooks.slack.com/services/T/B/x"}),
        ("discord", {}),
        ("discord", {"webhook_url": "http://discord.com/api/webhooks/1/secret"}),
        ("ntfy", {}),
        ("ntfy", {"server_url": "https://ntfy.sh/backups", "topic": "backups"}),
        ("ntfy", {"server_url": "https://ntfy.sh", "topic": "bad topic"}),
        ("ntfy", {"server_url": "https://ntfy.sh", "topic": "backups", "token": "bad token"}),
        ("pagerduty", {}),
        ("pagerduty", {"integration_key": ""}),
        ("pagerduty", {"integration_key": "bad key"}),
        ("pagerduty", {"integration_key": "x" * 65}),
        ("msteams", {}),
        ("msteams", {"webhook_url": "http://outlook.office.com/webhook/secret"}),
        ("apprise", {}),
        ("apprise", {"url": ""}),
        ("apprise", {"url": "   "}),
        ("apprise", {"url": 12}),
        ("telegram", {"bot_token": _TELEGRAM_TOKEN}),
        ("telegram", {"bot_token": "", "chat_id": "42"}),
        ("telegram", {"bot_token": _TELEGRAM_TOKEN, "chat_id": 42}),
        ("webhook", {}),
        ("webhook", {"url": "ftp://ops.example.com/hook"}),
        ("webhook", {"url": _WEBHOOK_URL, "secret": 12}),
    ],
)
async def test_invalid_config_is_permanent(channel_type: str, config: dict[str, Any]) -> None:
    transport = FakeTransport()
    with pytest.raises(DeliveryError) as caught:
        await send(_message(), _channel(channel_type, config), transport)
    assert caught.value.retryable is False
    assert str(caught.value) == "Invalid channel config"
    assert transport.requests == []
    assert transport.emails == []
    assert _SLACK_URL not in str(caught.value)
    assert _TELEGRAM_TOKEN not in str(caught.value)


async def test_disabled_and_unknown_channels_are_permanent() -> None:
    transport = FakeTransport()
    with pytest.raises(DeliveryError) as disabled:
        await send(
            _message(),
            _channel("slack", {"webhook_url": _SLACK_URL}, enabled=False),
            transport,
        )
    assert disabled.value.retryable is False
    assert str(disabled.value) == "Channel is disabled"

    with pytest.raises(DeliveryError) as unknown:
        await send(_message(), _channel("sms", {}), transport)
    assert unknown.value.retryable is False
    assert str(unknown.value) == "Unsupported channel type"
    assert transport.requests == []


async def test_default_transport_does_not_log_the_request_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204)

    outbound = HttpxSmtpTransport(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    url = f"https://api.telegram.org/bot{_TELEGRAM_TOKEN}/sendMessage"
    with caplog.at_level(logging.DEBUG):
        response = await outbound.request(
            "POST",
            url,
            json={"chat_id": "42", "text": _DOWN_TEXT},
        )
    assert response.status_code == 204
    assert _TELEGRAM_TOKEN not in caplog.text
    assert "api.telegram.org" not in caplog.text


def test_http_status_and_connection_errors() -> None:
    raise_for_status(200)
    raise_for_status(204)
    with pytest.raises(DeliveryError) as bad:
        raise_for_status(400)
    assert bad.value.retryable is False
    assert str(bad.value) == "HTTP 400"
    with pytest.raises(DeliveryError) as limited:
        raise_for_status(429)
    assert limited.value.retryable is True
    with pytest.raises(DeliveryError) as unavailable:
        raise_for_status(503)
    assert unavailable.value.retryable is True

    secret_url = "https://hooks.slack.com/services/T00/B00/secret"
    connection = error_from_httpx(httpx.ConnectError(secret_url))
    assert connection is not None
    assert connection.retryable is True
    assert str(connection) == "Connection failed"
    assert "hooks.slack.com" not in str(connection)
    timeout = error_from_httpx(
        httpx.ReadTimeout(f"https://api.telegram.org/bot{_TELEGRAM_TOKEN}/sendMessage")
    )
    assert timeout is not None
    assert timeout.retryable is True
    assert _TELEGRAM_TOKEN not in str(timeout)
    assert error_from_httpx(RuntimeError("nope")) is None


def _slack_config() -> dict[str, str]:
    return {"webhook_url": _SLACK_URL}


def _webhook_config() -> dict[str, str]:
    return {"url": _WEBHOOK_URL}


async def _down(
    email: str,
    *,
    name: str = "Nightly backup",
    channels: list[tuple[str, dict[str, Any], bool]] | None = None,
    now: datetime = _NOW,
) -> dict[str, Any]:
    async with session_factory() as session:
        created = await signup(session, "Ada", email, _PASSWORD)
        await disable_default_email_channel(session, created.workspace.id)
        monitor = await create_monitor(
            session,
            created.workspace.id,
            name=name,
            grace_period_seconds=300,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=now,
        )
        await mark_monitor_down(session, monitor, now)
        event = await session.scalar(
            select(Event).where(
                Event.monitor_id == monitor.id,
                Event.workspace_id == created.workspace.id,
                Event.type == "monitor.down",
            )
        )
        assert event is not None
        stored_channels = []
        for index, (channel_type, config, enabled) in enumerate(channels or []):
            channel = Channel(
                workspace_id=created.workspace.id,
                name=f"Channel {index}",
                type=channel_type,
                config=config,
                enabled=enabled,
            )
            session.add(channel)
            await session.flush()
            stored_channels.append(
                {"id": channel.id, "type": channel.type, "enabled": channel.enabled}
            )
        await session.commit()
        return {
            "monitor_id": monitor.id,
            "workspace_id": created.workspace.id,
            "event_id": event.id,
            "channels": stored_channels,
        }


async def _enqueue(now: datetime) -> uuid.UUID | None:
    async with session_factory() as session:
        try:
            event = await enqueue_one(session, now)
            if event is None:
                await session.rollback()
                return None
            event_id = event.id
            await session.commit()
            return event_id
        except Exception:
            await session.rollback()
            raise


async def _deliver(now: datetime, sender: Any, *, max_attempts: int = 5) -> uuid.UUID | None:
    async with session_factory() as session:
        try:
            notification = await deliver_one(
                session,
                now,
                sender=sender,
                max_attempts=max_attempts,
            )
            if notification is None:
                await session.rollback()
                return None
            notification_id = notification.id
            await session.commit()
            return notification_id
        except Exception:
            await session.rollback()
            raise


async def _state(event_id: uuid.UUID) -> dict[str, Any]:
    async with session_factory() as session:
        event = await session.get(Event, event_id)
        assert event is not None
        notes = (
            await session.scalars(
                select(Notification)
                .where(Notification.event_id == event_id)
                .order_by(Notification.created_at, Notification.id)
            )
        ).all()
        rendered = []
        for note in notes:
            attempts = (
                await session.scalars(
                    select(NotificationAttempt)
                    .where(NotificationAttempt.notification_id == note.id)
                    .order_by(NotificationAttempt.attempt_number)
                )
            ).all()
            rendered.append(
                {
                    "id": note.id,
                    "channel_id": note.channel_id,
                    "workspace_id": note.workspace_id,
                    "status": note.status,
                    "attempt_count": note.attempt_count,
                    "last_error": note.last_error,
                    "sent_at": note.sent_at,
                    "next_attempt_at": note.next_attempt_at,
                    "attempts": [
                        {
                            "number": item.attempt_number,
                            "status": item.status,
                            "error": item.error,
                            "workspace_id": item.workspace_id,
                        }
                        for item in attempts
                    ],
                }
            )
        return {
            "type": event.type,
            "processed_at": event.processed_at,
            "workspace_id": event.workspace_id,
            "notifications": rendered,
        }


async def _connection_error(message: AlertMessage, channel: Channel) -> None:
    raise DeliveryError("Connection failed", retryable=True)


async def test_retryable_connection_error_stays_pending() -> None:
    prepared = await _down(
        "retry-once@example.com",
        channels=[("slack", _slack_config(), True)],
    )
    assert await _enqueue(_NOW) == prepared["event_id"]

    async def sender(message: AlertMessage, channel: Channel) -> None:
        assert message.monitor_name == "Nightly backup"
        assert message.event_type == "monitor.down"
        assert channel.workspace_id == prepared["workspace_id"]
        raise DeliveryError("Connection failed", retryable=True)

    assert await _deliver(_NOW, sender) is not None
    state = await _state(prepared["event_id"])
    assert state["processed_at"] is None
    assert len(state["notifications"]) == 1
    note = state["notifications"][0]
    assert note["status"] == "pending"
    assert note["attempt_count"] == 1
    assert note["last_error"] == "Connection failed"
    assert note["next_attempt_at"] == _NOW + timedelta(minutes=1)
    assert note["sent_at"] is None
    assert note["workspace_id"] == prepared["workspace_id"]
    assert note["attempts"] == [
        {
            "number": 1,
            "status": "failed",
            "error": "Connection failed",
            "workspace_id": prepared["workspace_id"],
        }
    ]


async def test_deliver_before_next_attempt_does_not_send() -> None:
    prepared = await _down(
        "not-yet@example.com",
        channels=[("slack", _slack_config(), True)],
    )
    await _enqueue(_NOW)
    await _deliver(_NOW, _connection_error)
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1

    early = _NOW + timedelta(minutes=1) - timedelta(seconds=1)
    assert await _deliver(early, sender) is None
    assert calls == 0
    state = await _state(prepared["event_id"])
    assert state["processed_at"] is None
    assert state["notifications"][0]["status"] == "pending"
    assert state["notifications"][0]["attempt_count"] == 1


async def test_deliver_at_next_attempt_sends_and_closes_the_event() -> None:
    prepared = await _down(
        "retry-then-send@example.com",
        channels=[("slack", _slack_config(), True)],
    )
    await _enqueue(_NOW)
    await _deliver(_NOW, _connection_error)
    due = _NOW + timedelta(minutes=1)
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1
        assert message.text.startswith("Down: Nightly backup\nTime: ")
        assert "UTC" in message.text
        assert "hooks.slack.com" not in message.text

    assert await _deliver(due, sender) is not None
    assert calls == 1
    state = await _state(prepared["event_id"])
    assert state["processed_at"] == due
    note = state["notifications"][0]
    assert note["status"] == "sent"
    assert note["sent_at"] == due
    assert note["attempt_count"] == 2
    assert note["last_error"] is None
    assert note["next_attempt_at"] is None
    assert [item["status"] for item in note["attempts"]] == ["failed", "sent"]
    assert note["attempts"][0]["error"] == "Connection failed"
    assert note["attempts"][1]["error"] is None


async def test_http_400_fails_immediately_and_does_not_retry() -> None:
    prepared = await _down(
        "http-400@example.com",
        channels=[("slack", _slack_config(), True)],
    )
    await _enqueue(_NOW)
    transport = FakeTransport(status_code=400)
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1
        await send(message, channel, transport)

    assert await _deliver(_NOW, sender) is not None
    state = await _state(prepared["event_id"])
    assert state["processed_at"] == _NOW
    note = state["notifications"][0]
    assert note["status"] == "failed"
    assert note["attempt_count"] == 1
    assert note["last_error"] == "HTTP 400"
    assert note["attempts"] == [
        {
            "number": 1,
            "status": "failed",
            "error": "HTTP 400",
            "workspace_id": prepared["workspace_id"],
        }
    ]
    assert "hooks.slack.com" not in note["last_error"]
    assert await _deliver(_NOW + timedelta(minutes=30), sender) is None
    assert calls == 1
    assert len(transport.requests) == 1


async def test_fifth_retryable_failure_is_terminal() -> None:
    prepared = await _down(
        "five-failures@example.com",
        channels=[("webhook", _webhook_config(), True)],
    )
    await _enqueue(_NOW)
    moment = _NOW
    for attempt, minutes in enumerate((1, 2, 4, 8), start=1):
        assert await _deliver(moment, _connection_error) is not None
        state = await _state(prepared["event_id"])
        note = state["notifications"][0]
        assert note["status"] == "pending"
        assert note["attempt_count"] == attempt
        assert note["next_attempt_at"] == moment + timedelta(minutes=minutes)
        assert state["processed_at"] is None
        assert len(note["attempts"]) == attempt
        moment = note["next_attempt_at"]

    assert await _deliver(moment, _connection_error) is not None
    state = await _state(prepared["event_id"])
    note = state["notifications"][0]
    assert note["status"] == "failed"
    assert note["attempt_count"] == 5
    assert [item["status"] for item in note["attempts"]] == ["failed"] * 5
    assert state["processed_at"] == moment
    assert await _deliver(moment + timedelta(minutes=16), _connection_error) is None


async def test_long_errors_are_truncated() -> None:
    prepared = await _down(
        "long-error@example.com",
        channels=[("slack", _slack_config(), True)],
    )
    await _enqueue(_NOW)

    async def sender(message: AlertMessage, channel: Channel) -> None:
        raise DeliveryError("e" * 600, retryable=False)

    await _deliver(_NOW, sender)
    note = (await _state(prepared["event_id"]))["notifications"][0]
    assert note["status"] == "failed"
    assert note["last_error"] == "e" * 500
    assert note["attempts"][0]["error"] == "e" * 500


async def test_two_channels_are_enqueued_once() -> None:
    prepared = await _down(
        "two-channels@example.com",
        channels=[
            ("slack", _slack_config(), True),
            ("webhook", _webhook_config(), True),
        ],
    )
    assert await _enqueue(_NOW) == prepared["event_id"]
    state = await _state(prepared["event_id"])
    assert state["processed_at"] is None
    assert len(state["notifications"]) == 2
    assert {note["channel_id"] for note in state["notifications"]} == {
        channel["id"] for channel in prepared["channels"]
    }
    assert {note["workspace_id"] for note in state["notifications"]} == {prepared["workspace_id"]}
    assert await _enqueue(_NOW) is None
    assert len((await _state(prepared["event_id"]))["notifications"]) == 2

    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise DeliveryError("HTTP 400", retryable=False)

    await _deliver(_NOW, sender)
    assert (await _state(prepared["event_id"]))["processed_at"] is None
    await _deliver(_NOW, sender)
    closed = await _state(prepared["event_id"])
    assert closed["processed_at"] == _NOW
    assert calls == 2
    assert sorted(note["status"] for note in closed["notifications"]) == ["failed", "sent"]


async def test_channels_stay_in_their_workspace() -> None:
    first = await _down(
        "workspace-a@example.com",
        name="Alpha",
        channels=[("slack", _slack_config(), True)],
    )
    second = await _down(
        "workspace-b@example.com",
        name="Beta",
        channels=[("webhook", _webhook_config(), True)],
    )
    claimed = {await _enqueue(_NOW), await _enqueue(_NOW)}
    assert claimed == {first["event_id"], second["event_id"]}
    assert await _enqueue(_NOW) is None

    alpha = await _state(first["event_id"])
    beta = await _state(second["event_id"])
    assert len(alpha["notifications"]) == 1
    assert len(beta["notifications"]) == 1
    assert alpha["notifications"][0]["workspace_id"] == first["workspace_id"]
    assert alpha["notifications"][0]["channel_id"] == first["channels"][0]["id"]
    assert beta["notifications"][0]["workspace_id"] == second["workspace_id"]
    assert beta["notifications"][0]["channel_id"] == second["channels"][0]["id"]
    assert first["workspace_id"] != second["workspace_id"]


async def test_disabled_or_missing_channels_process_the_event() -> None:
    turned_off = await _down(
        "disabled-later@example.com",
        channels=[("slack", _slack_config(), True)],
    )
    await _enqueue(_NOW)
    async with session_factory() as session:
        channel = await session.get(Channel, turned_off["channels"][0]["id"])
        assert channel is not None
        channel.enabled = False
        await session.commit()
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1

    await _deliver(_NOW, sender)
    assert calls == 0
    turned_off_state = await _state(turned_off["event_id"])
    assert turned_off_state["processed_at"] == _NOW
    note = turned_off_state["notifications"][0]
    assert note["status"] == "failed"
    assert note["last_error"] == "Channel is disabled"
    assert note["attempts"][0]["status"] == "failed"

    mixed = await _down(
        "mixed-channels@example.com",
        channels=[
            ("slack", _slack_config(), True),
            ("webhook", _webhook_config(), False),
        ],
    )
    await _enqueue(_NOW)
    mixed_state = await _state(mixed["event_id"])
    assert mixed_state["processed_at"] is None
    assert len(mixed_state["notifications"]) == 1
    assert mixed_state["notifications"][0]["channel_id"] == mixed["channels"][0]["id"]

    disabled = await _down(
        "disabled-only@example.com",
        channels=[("slack", _slack_config(), False)],
    )
    assert await _enqueue(_NOW) == disabled["event_id"]
    disabled_state = await _state(disabled["event_id"])
    assert disabled_state["notifications"] == []
    assert disabled_state["processed_at"] == _NOW

    empty = await _down("no-channels@example.com")
    assert await _enqueue(_NOW) == empty["event_id"]
    empty_state = await _state(empty["event_id"])
    assert empty_state["notifications"] == []
    assert empty_state["processed_at"] == _NOW


async def test_staying_down_alerts_once_and_recovery_alerts_again() -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "stay-down@example.com", _PASSWORD)
        await disable_default_email_channel(session, created.workspace.id)
        monitor = await create_monitor(
            session,
            created.workspace.id,
            name="Nightly backup",
            grace_period_seconds=300,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=_NOW,
        )
        await mark_monitor_down(session, monitor, _NOW)
        await mark_monitor_down(session, monitor, _LATER)
        channel = Channel(
            workspace_id=created.workspace.id,
            name="Slack",
            type="slack",
            config=_slack_config(),
            enabled=True,
        )
        session.add(channel)
        await session.commit()
        monitor_id = monitor.id
        workspace_id = created.workspace.id

    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Event)
                .where(Event.monitor_id == monitor_id)
                .order_by(Event.created_at, Event.id)
            )
        ).all()
        down_rows = [
            {"id": row.id, "type": row.type, "processed_at": row.processed_at, "workspace_id": row.workspace_id}
            for row in rows
        ]
    assert [row["type"] for row in down_rows] == ["monitor.down"]
    assert down_rows[0]["processed_at"] is None
    assert down_rows[0]["workspace_id"] == workspace_id
    down_event_id = down_rows[0]["id"]

    assert await _enqueue(_LATER) == down_event_id
    assert await _enqueue(_LATER) is None
    down_state = await _state(down_event_id)
    assert len(down_state["notifications"]) == 1
    assert down_state["notifications"][0]["workspace_id"] == workspace_id

    async with session_factory() as session:
        stored = await session.get(Monitor, monitor_id)
        assert stored is not None
        await mark_succeeded(session, stored, _LATER)
        await session.commit()

    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Event)
                .where(Event.monitor_id == monitor_id)
                .order_by(Event.created_at, Event.id)
            )
        ).all()
        stored_events = [
            {"id": row.id, "type": row.type, "processed_at": row.processed_at, "workspace_id": row.workspace_id}
            for row in rows
        ]
    assert [row["type"] for row in stored_events] == ["monitor.down", "monitor.recovered"]
    recovered = stored_events[1]
    assert recovered["processed_at"] is None
    assert recovered["workspace_id"] == workspace_id

    assert await _enqueue(_LATER) == recovered["id"]
    assert await _enqueue(_LATER) is None
    recovered_state = await _state(recovered["id"])
    assert len(recovered_state["notifications"]) == 1
    assert recovered_state["notifications"][0]["id"] != down_state["notifications"][0]["id"]
    assert (
        recovered_state["notifications"][0]["channel_id"]
        == down_state["notifications"][0]["channel_id"]
    )
    assert recovered_state["notifications"][0]["workspace_id"] == workspace_id
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(Notification))
    assert int(count or 0) == 2


async def test_pause_resume_and_ping_are_not_enqueued() -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "ignore-events@example.com", _PASSWORD)
        monitor = await create_monitor(
            session,
            created.workspace.id,
            name="Nightly backup",
            grace_period_seconds=300,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=_NOW,
        )
        await mark_succeeded(session, monitor, _NOW)
        await mark_paused(session, monitor, _NOW)
        await mark_resumed(session, monitor, _LATER)
        events = (
            await session.scalars(select(Event).where(Event.monitor_id == monitor.id))
        ).all()
        assert {event.type for event in events} == {
            "ping.received",
            "monitor.paused",
            "monitor.resumed",
        }
        for event in events:
            event.processed_at = None
        session.add(
            Channel(
                workspace_id=created.workspace.id,
                name="Slack",
                type="slack",
                config=_slack_config(),
                enabled=True,
            )
        )
        await session.commit()

    assert await _enqueue(_LATER) is None
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(Notification))
    assert int(count or 0) == 0


async def _select(prepared: dict[str, Any], channel_ids: list[uuid.UUID]) -> None:
    async with session_factory() as session:
        await replace_monitor_channels(
            session,
            prepared["workspace_id"],
            prepared["monitor_id"],
            channel_ids,
        )
        await session.commit()


async def _recover(monitor_id: uuid.UUID) -> uuid.UUID:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        await mark_succeeded(session, monitor, _LATER)
        await session.commit()
    async with session_factory() as session:
        event = await session.scalar(
            select(Event).where(
                Event.monitor_id == monitor_id,
                Event.type == "monitor.recovered",
            )
        )
        assert event is not None
        return event.id


async def _notification_count(channel_id: uuid.UUID) -> int:
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(Notification).where(Notification.channel_id == channel_id)
        )
        return int(count or 0)


async def test_down_and_recovery_notify_only_the_selected_channel() -> None:
    prepared = await _down(
        "selected@example.com",
        channels=[
            ("slack", _slack_config(), True),
            ("webhook", _webhook_config(), True),
        ],
    )
    chosen = prepared["channels"][0]["id"]
    quiet = prepared["channels"][1]["id"]
    await _select(prepared, [chosen])

    assert await _enqueue(_NOW) == prepared["event_id"]
    assert await _enqueue(_NOW) is None
    down = await _state(prepared["event_id"])
    assert down["processed_at"] is None
    assert [note["channel_id"] for note in down["notifications"]] == [chosen]
    assert down["notifications"][0]["workspace_id"] == prepared["workspace_id"]
    async with session_factory() as session:
        event = await session.get(Event, prepared["event_id"])
        assert event is not None
        assert event.payload == {"from_status": "new"}

    recovered_id = await _recover(prepared["monitor_id"])
    assert await _enqueue(_LATER) == recovered_id
    assert await _enqueue(_LATER) is None
    recovered = await _state(recovered_id)
    assert recovered["processed_at"] is None
    assert [note["channel_id"] for note in recovered["notifications"]] == [chosen]
    assert recovered["notifications"][0]["id"] != down["notifications"][0]["id"]
    assert recovered["notifications"][0]["workspace_id"] == prepared["workspace_id"]
    assert await _notification_count(quiet) == 0
    assert await _notification_count(chosen) == 2


async def test_empty_channel_set_records_the_event_and_sends_nothing() -> None:
    prepared = await _down(
        "empty-set@example.com",
        channels=[
            ("slack", _slack_config(), True),
            ("webhook", _webhook_config(), True),
        ],
    )
    await _select(prepared, [])
    assert await _enqueue(_NOW) == prepared["event_id"]
    state = await _state(prepared["event_id"])
    assert state["type"] == "monitor.down"
    assert state["notifications"] == []
    assert state["processed_at"] == _NOW
    assert await _notification_count(prepared["channels"][0]["id"]) == 0
    assert await _notification_count(prepared["channels"][1]["id"]) == 0
    async with session_factory() as session:
        monitor = await session.get(Monitor, prepared["monitor_id"])
        assert monitor is not None
        assert monitor.channels_customized is True


async def test_unreplaced_monitor_alerts_a_channel_created_later() -> None:
    prepared = await _down(
        "created-later@example.com",
        channels=[("slack", _slack_config(), True)],
    )
    async with session_factory() as session:
        monitor = await session.get(Monitor, prepared["monitor_id"])
        assert monitor is not None
        assert monitor.channels_customized is False
        later = Channel(
            workspace_id=prepared["workspace_id"],
            name="Later",
            type="webhook",
            config=_webhook_config(),
            enabled=True,
        )
        session.add(later)
        await session.commit()
        later_id = later.id

    assert await _enqueue(_NOW) == prepared["event_id"]
    state = await _state(prepared["event_id"])
    assert state["processed_at"] is None
    assert {note["channel_id"] for note in state["notifications"]} == {
        prepared["channels"][0]["id"],
        later_id,
    }
    assert {note["workspace_id"] for note in state["notifications"]} == {prepared["workspace_id"]}
    assert await _enqueue(_NOW) is None
    assert len((await _state(prepared["event_id"]))["notifications"]) == 2


async def test_disabled_stored_channel_is_skipped_until_enabled() -> None:
    prepared = await _down(
        "stored-disabled@example.com",
        channels=[
            ("slack", _slack_config(), True),
            ("webhook", _webhook_config(), True),
        ],
    )
    kept = prepared["channels"][0]["id"]
    paused = prepared["channels"][1]["id"]
    await _select(prepared, [kept, paused])
    async with session_factory() as session:
        channel = await session.get(Channel, paused)
        assert channel is not None
        channel.enabled = False
        await session.commit()

    assert await _enqueue(_NOW) == prepared["event_id"]
    down = await _state(prepared["event_id"])
    assert [note["channel_id"] for note in down["notifications"]] == [kept]
    assert await _notification_count(paused) == 0

    async with session_factory() as session:
        channel = await session.get(Channel, paused)
        assert channel is not None
        channel.enabled = True
        await session.commit()
    recovered_id = await _recover(prepared["monitor_id"])
    assert await _enqueue(_LATER) == recovered_id
    recovered = await _state(recovered_id)
    assert {note["channel_id"] for note in recovered["notifications"]} == {kept, paused}
    assert await _notification_count(paused) == 1


async def test_removed_channel_is_skipped() -> None:
    prepared = await _down(
        "removed-channel@example.com",
        channels=[
            ("slack", _slack_config(), True),
            ("webhook", _webhook_config(), True),
            ("email", {"to": "ada@example.com"}, True),
        ],
    )
    chosen = prepared["channels"][0]["id"]
    removed = prepared["channels"][1]["id"]
    unselected = prepared["channels"][2]["id"]
    await _select(prepared, [chosen, removed])
    async with session_factory() as session:
        await delete_channel(session, prepared["workspace_id"], removed)
        monitor = await session.get(Monitor, prepared["monitor_id"])
        assert monitor is not None
        assert monitor.channels_customized is True
        await session.commit()

    assert await _enqueue(_NOW) == prepared["event_id"]
    state = await _state(prepared["event_id"])
    assert [note["channel_id"] for note in state["notifications"]] == [chosen]
    assert state["notifications"][0]["workspace_id"] == prepared["workspace_id"]
    assert await _notification_count(removed) == 0
    assert await _notification_count(unselected) == 0
    async with session_factory() as session:
        monitor = await session.get(Monitor, prepared["monitor_id"])
        assert monitor is not None
        assert monitor.channels_customized is True


def _alert_channels(workspace_id: uuid.UUID) -> list[Channel]:
    return [
        Channel(
            workspace_id=workspace_id,
            name="Mail",
            type="email",
            config={"to": "ada@example.com"},
            enabled=True,
        ),
        Channel(
            workspace_id=workspace_id,
            name="Slack",
            type="slack",
            config=_slack_config(),
            enabled=True,
        ),
        Channel(
            workspace_id=workspace_id,
            name="Telegram",
            type="telegram",
            config={"bot_token": _TELEGRAM_TOKEN, "chat_id": "42"},
            enabled=True,
        ),
        Channel(
            workspace_id=workspace_id,
            name="Hook",
            type="webhook",
            config=_webhook_config(),
            enabled=True,
        ),
    ]


async def _deliver_channels(now: datetime, transport: FakeTransport) -> list[AlertMessage]:
    """Enqueue the one waiting event and send it through every pending channel."""
    async with session_factory() as session:
        event = await enqueue_one(session, now)
        assert event is not None
        await session.commit()
    sent: list[AlertMessage] = []

    async def sender(message: AlertMessage, channel: Channel) -> None:
        sent.append(message)
        await send(message, channel, transport)

    for _ in range(4):
        async with session_factory() as session:
            note = await deliver_one(session, now, sender=sender)
            assert note is not None
            await session.commit()
    async with session_factory() as session:
        assert await deliver_one(session, now, sender=sender) is None
        await session.rollback()
    return sent


def _channel_texts(transport: FakeTransport) -> tuple[str, str, str, dict[str, Any]]:
    assert len(transport.emails) == 1
    mail = transport.emails[0]["body"]
    assert isinstance(mail, str)
    slack = next(item for item in transport.requests if item["url"] == _SLACK_URL)
    telegram = next(item for item in transport.requests if "api.telegram.org" in item["url"])
    hook = next(item for item in transport.requests if item["url"] == _WEBHOOK_URL)
    assert slack["json"]["text"] == mail.split("\n", 1)[0]
    first, rest = mail.split("\n", 1)
    telegram_text = telegram["json"]["text"]
    assert telegram["json"]["parse_mode"] == "HTML"
    assert telegram_text.startswith(f"<b>{first}</b>\n")
    assert rest.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") in telegram_text
    return mail, slack["json"]["text"], telegram_text, hook["json"]


async def test_description_alert_text_follows_the_stored_runbook(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", 2525)
    monkeypatch.setattr(settings, "smtp_username", "mailer")
    monkeypatch.setattr(settings, "smtp_password", "smtp-secret")
    monkeypatch.setattr(settings, "smtp_from", "alerts@example.com")
    monkeypatch.setattr(settings, "smtp_starttls", True)
    monkeypatch.setattr(settings, "frontend_origin", "https://alerty.in")

    with caplog.at_level(logging.DEBUG):
        async with session_factory() as session:
            plain_account = await signup(session, "Ada", "plain-alert@example.com", _PASSWORD)
            await disable_default_email_channel(session, plain_account.workspace.id)
            plain = await create_monitor(
                session,
                plain_account.workspace.id,
                name="Nightly backup",
                grace_period_seconds=300,
                project_id=None,
                tags=[],
                schedule=_INTERVAL,
                now=_NOW,
            )
            session.add_all(_alert_channels(plain_account.workspace.id))
            await mark_monitor_down(session, plain, _NOW)
            await session.commit()
        plain_transport = FakeTransport()
        plain_sent = await _deliver_channels(_NOW, plain_transport)
        plain_mail, _, _, plain_hook = _channel_texts(plain_transport)
        assert plain_sent[0].project_name is None
        assert plain_sent[0].down_for is None
        assert plain_sent[0].text == (
            f"Down: Nightly backup\n"
            f"Time: {plain_sent[0].occurred_stamp}\n"
            f"\n"
            f"Open: https://alerty.in/monitors/{plain.id}"
        )
        assert "Runbook:" not in plain_mail
        assert plain_hook == plain_sent[0].webhook_body()
        assert "description" not in plain_hook
        assert "body" not in plain_hook
        assert "project" not in plain_hook
        assert plain_hook["url"] == f"https://alerty.in/monitors/{plain.id}"

        async with session_factory() as session:
            created = await signup(session, "Ada", "runbook-alert@example.com", _PASSWORD)
            await disable_default_email_channel(session, created.workspace.id)
            monitor = await create_monitor(
                session,
                created.workspace.id,
                name="Nightly backup",
                grace_period_seconds=300,
                project_id=None,
                tags=[],
                schedule=_INTERVAL,
                now=_NOW,
                description=_RUNBOOK,
            )
            monitor_id = monitor.id
            workspace_id = created.workspace.id
            token = monitor.ping_token
            session.add_all(_alert_channels(workspace_id))
            await mark_monitor_down(session, monitor, _NOW)
            await session.commit()

        down_transport = FakeTransport()
        down_sent = await _deliver_channels(_NOW, down_transport)
        down_mail, _, _, down_hook = _channel_texts(down_transport)
        assert down_sent[0].down_for is None
        assert down_mail == (
            f"Down: Nightly backup\n"
            f"Time: {down_sent[0].occurred_stamp}\n"
            f"Runbook: {_RUNBOOK}\n"
            f"\n"
            f"Open: https://alerty.in/monitors/{monitor_id}"
        )
        assert down_hook["description"] == _RUNBOOK
        assert "body" not in down_hook
        assert "project" not in down_hook
        assert down_hook["url"] == f"https://alerty.in/monitors/{monitor_id}"
        assert down_hook["event"] == "monitor.down"

        async with session_factory() as session:
            await record_ping(session, token, PingKind.SUCCESS, _LATER)
            await session.commit()
        recovered_transport = FakeTransport()
        recovered_sent = await _deliver_channels(_LATER, recovered_transport)
        recovered_mail, _, _, recovered_hook = _channel_texts(recovered_transport)
        assert recovered_sent[0].down_for is None
        assert recovered_mail == (
            f"Recovered: Nightly backup\n"
            f"Time: {recovered_sent[0].occurred_stamp}\n"
            f"Runbook: {_RUNBOOK}\n"
            f"\n"
            f"Open: https://alerty.in/monitors/{monitor_id}"
        )
        assert recovered_hook["description"] == _RUNBOOK
        assert "body" not in recovered_hook
        assert recovered_hook["url"] == f"https://alerty.in/monitors/{monitor_id}"
        assert recovered_hook["event"] == "monitor.recovered"

        with_body_at = _LATER + timedelta(minutes=30)
        async with session_factory() as session:
            await record_ping(session, token, PingKind.FAIL, with_body_at, body="disk full")
            await session.commit()
        body_transport = FakeTransport()
        body_sent = await _deliver_channels(with_body_at, body_transport)
        body_mail, _, _, body_hook = _channel_texts(body_transport)
        assert body_mail == (
            f"Down: Nightly backup\n"
            f"Time: {body_sent[0].occurred_stamp}\n"
            f"Runbook: {_RUNBOOK}\n"
            "\n"
            "Last ping:\n"
            "disk full\n"
            "\n"
            f"Open: https://alerty.in/monitors/{monitor_id}"
        )
        assert body_hook["description"] == _RUNBOOK
        assert body_hook["body"] == "disk full"

        cleared_at = _LATER + timedelta(hours=1)
        async with session_factory() as session:
            await record_ping(session, token, PingKind.SUCCESS, cleared_at, body="cleared")
            await session.commit()
        await _deliver_channels(cleared_at, FakeTransport())
        again_at = cleared_at + timedelta(minutes=5)
        async with session_factory() as session:
            await update_monitor(
                session,
                workspace_id,
                monitor_id,
                now=again_at,
                description="   ",
            )
            await record_ping(session, token, PingKind.FAIL, again_at, body="disk full")
            await session.commit()
        later_transport = FakeTransport()
        later_sent = await _deliver_channels(again_at, later_transport)
        later_mail, _, _, later_hook = _channel_texts(later_transport)
        assert later_mail == (
            f"Down: Nightly backup\n"
            f"Time: {later_sent[0].occurred_stamp}\n"
            "\n"
            "Last ping:\n"
            "disk full\n"
            "\n"
            f"Open: https://alerty.in/monitors/{monitor_id}"
        )
        assert "Runbook:" not in later_mail
        assert "description" not in later_hook
        assert later_hook["body"] == "disk full"

        async with session_factory() as session:
            rows = (
                await session.scalars(
                    select(Event)
                    .where(Event.monitor_id == monitor_id, Event.type == "monitor.down")
                    .order_by(Event.created_at, Event.id)
                )
            ).all()
        assert [row.payload.get("description") for row in rows] == [_RUNBOOK, _RUNBOOK, None]
        assert "description" not in rows[2].payload
        assert rows[2].payload["body"] == "disk full"

    assert _RUNBOOK not in caplog.text
