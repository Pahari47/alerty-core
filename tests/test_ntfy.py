"""ntfy topics. The transport fake never dials out."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from alertify.auth.service import signup
from alertify.channels import deliver_test_alert
from alertify.db.models.delivery import Channel, Event, Notification
from alertify.db.models.plan import Plan
from alertify.db.session import session_factory
from alertify.monitors import create_monitor
from alertify.monitors.status import mark_monitor_down
from alertify.notifications import deliver_one, enqueue_one, send
from alertify.notifications.message import AlertMessage
from services.api.main import app
from tests.conftest import confirm_signup, disable_default_email_channel
from services.api.routers.channels import get_test_sender

UTC = timezone.utc
_PASSWORD = "correct-horse"
_FREE_PLAN_ID = uuid.UUID("b7c1e4a0-6d28-4f5a-9c31-0a8e2f6d4b17")
_PLAN_FIELDS = (
    "max_monitors",
    "min_interval_seconds",
    "history_retention_days",
    "allowed_channels",
)
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_NOW = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
_OCCURRED = datetime(2026, 3, 13, 15, 4, tzinfo=UTC)
_MONITOR_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_WORKSPACE_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
_SERVER = "https://ntfy.sh"
_TOPIC = "backups"
_TOKEN = "tk_ntfy_secret"
_POST_URL = f"{_SERVER}/{_TOPIC}"
_TEST_TEXT = "Alerty test alert."
_RUNBOOK = "Restart the backup job"
_BODY = "disk full on the client host"
_WITHOUT_NTFY = ["email", "slack", "telegram", "webhook", "discord"]
_STORED = {"server_url": _SERVER, "topic": _TOPIC}


class _FakeTransport:
    """Records channel calls. It never dials out."""

    def __init__(self, *, status_code: int = 200) -> None:
        self.status_code = status_code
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
            {
                "method": method,
                "url": url,
                "json": json,
                "headers": dict(headers or {}),
            }
        )
        return type("Response", (), {"status_code": self.status_code})()

    async def send_mail(self, **kwargs: Any) -> None:
        raise AssertionError("ntfy does not send mail")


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


def _channel(config: dict[str, Any]) -> Channel:
    return Channel(
        workspace_id=_WORKSPACE_ID,
        name="ntfy",
        type="ntfy",
        config=config,
        enabled=True,
    )


async def _signup(client: AsyncClient, *, email: str) -> None:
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


async def test_ntfy_test_send_posts_the_sentence_and_hides_the_url(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _signup(client, email="ntfy-test@example.com")
    created = await client.post(
        "/v1/channels",
        json={
            "name": "Ops ntfy",
            "type": "ntfy",
            "config": {
                "server_url": f"  {_SERVER}/  ",
                "topic": _TOPIC,
                "token": _TOKEN,
                "note": "drop me",
            },
        },
    )
    assert created.status_code == 201
    assert created.json()["config"] == {**_STORED, "token": _TOKEN}
    channel_id = uuid.UUID(created.json()["id"])

    transport = _FakeTransport()
    async with session_factory() as session:
        channel = await session.get(Channel, channel_id)
        assert channel is not None
        assert dict(channel.config) == {**_STORED, "token": _TOKEN}
        with caplog.at_level(logging.DEBUG):
            await deliver_test_alert(channel, transport)

    assert transport.requests == [
        {
            "method": "POST",
            "url": _POST_URL,
            "json": {"title": _TEST_TEXT, "message": _TEST_TEXT},
            "headers": {"Authorization": f"Bearer {_TOKEN}"},
        }
    ]
    assert _POST_URL not in caplog.text
    assert _SERVER not in caplog.text
    assert _TOPIC not in caplog.text
    assert _TOKEN not in caplog.text


async def test_ntfy_without_a_token_stores_no_token_and_sends_no_authorization(
    client: AsyncClient,
) -> None:
    await _signup(client, email="ntfy-open@example.com")
    configs: list[dict[str, object]] = [
        {"server_url": _SERVER, "topic": _TOPIC},
        {"server_url": _SERVER, "topic": _TOPIC, "token": None},
        {"server_url": _SERVER, "topic": _TOPIC, "token": ""},
        {"server_url": _SERVER, "topic": _TOPIC, "token": "   "},
    ]
    for config in configs:
        created = await client.post(
            "/v1/channels",
            json={"name": "Ops ntfy", "type": "ntfy", "config": config},
        )
        assert created.status_code == 201, config
        assert created.json()["config"] == _STORED
        assert "token" not in created.json()["config"]
        channel_id = uuid.UUID(created.json()["id"])

        transport = _FakeTransport()
        async with session_factory() as session:
            channel = await session.get(Channel, channel_id)
            assert channel is not None
            assert dict(channel.config) == _STORED
            assert "token" not in dict(channel.config)
            await deliver_test_alert(channel, transport)

        assert transport.requests == [
            {
                "method": "POST",
                "url": _POST_URL,
                "json": {"title": _TEST_TEXT, "message": _TEST_TEXT},
                "headers": {},
            }
        ]
        assert "Authorization" not in transport.requests[0]["headers"]


async def test_ntfy_down_alert_includes_the_name_runbook_and_body() -> None:
    down = _message(body=_BODY, description=_RUNBOOK)
    transport = _FakeTransport()
    await send(down, _channel(_STORED), transport)
    assert transport.requests == [
        {
            "method": "POST",
            "url": _POST_URL,
            "json": {"title": down.subject, "message": down.text, "priority": 5},
            "headers": {},
        }
    ]
    assert down.subject == "Down: Nightly backup"
    posted = transport.requests[0]["json"]["message"]
    assert "Nightly backup" in posted
    assert f"Runbook: {_RUNBOOK}" in posted
    assert _BODY in posted


async def test_ntfy_cuts_a_message_over_4096_bytes_on_a_code_point() -> None:
    line = _message().text
    glue = f"{line}\n\nLast ping:\n"
    emoji = "😀"
    assert len(emoji.encode("utf-8")) == 4
    pad = 4094 - len(glue.encode("utf-8"))
    assert pad > 0
    long = _message(body=("n" * pad) + emoji + "more")
    raw = long.text.encode("utf-8")
    assert len(raw) > 4096
    assert raw[4094:4098] == emoji.encode("utf-8")

    transport = _FakeTransport()
    await send(long, _channel({**_STORED, "token": _TOKEN}), transport)
    posted = transport.requests[0]["json"]["message"]
    assert isinstance(posted, str)
    posted_bytes = posted.encode("utf-8")
    assert len(posted_bytes) <= 4096
    assert len(posted_bytes) == 4094
    assert posted.startswith("Down: Nightly backup")
    assert raw.startswith(posted_bytes)
    assert not posted.endswith("...")
    assert transport.requests[0]["json"]["title"] == long.subject
    assert transport.requests[0]["headers"] == {"Authorization": f"Bearer {_TOKEN}"}


async def test_bad_topic_and_server_path_are_rejected_and_store_nothing(
    client: AsyncClient,
) -> None:
    await _signup(client, email="ntfy-invalid@example.com")
    before = await _count_channels()
    rejected = [
        {"server_url": _SERVER, "topic": "bad topic"},
        {"server_url": f"{_SERVER}/{_TOPIC}", "topic": _TOPIC},
        {"server_url": _SERVER, "topic": _TOPIC, "token": "bad token"},
    ]
    for config in rejected:
        response = await client.post(
            "/v1/channels",
            json={"name": "Ops ntfy", "type": "ntfy", "config": config},
        )
        assert response.status_code == 400, config
        assert response.json() == {"detail": "Invalid channel config"}
    assert await _count_channels() == before


async def test_plan_without_ntfy_rejects_create(client: AsyncClient) -> None:
    await _signup(client, email="ntfy-plan@example.com")
    created = await client.post(
        "/v1/channels",
        json={"name": "Ops ntfy", "type": "ntfy", "config": _STORED},
    )
    assert created.status_code == 201
    channel_id = created.json()["id"]
    before = await _count_channels()

    async with _changed_plan(allowed_channels=_WITHOUT_NTFY):
        rejected = await client.post(
            "/v1/channels",
            json={"name": "Other ntfy", "type": "ntfy", "config": _STORED},
        )
        assert rejected.status_code == 400
        assert rejected.json() == {"detail": "Plan does not allow ntfy channels."}
        assert await _count_channels() == before

        renamed = await client.patch(
            f"/v1/channels/{channel_id}",
            json={"name": "Still ntfy"},
        )
        assert renamed.status_code == 200
        assert renamed.json()["name"] == "Still ntfy"
        assert renamed.json()["type"] == "ntfy"

        calls: list[uuid.UUID] = []

        async def sender(channel: Channel) -> None:
            calls.append(channel.id)

        app.dependency_overrides[get_test_sender] = lambda: sender
        tested = await client.post(f"/v1/channels/{channel_id}/test")
        assert tested.status_code == 204
        assert calls == [uuid.UUID(channel_id)]


async def test_deliver_one_401_fails_on_the_first_attempt() -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "ntfy-401@example.com", _PASSWORD)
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
        session.add(
            Channel(
                workspace_id=created.workspace.id,
                name="ntfy",
                type="ntfy",
                config=_STORED,
                enabled=True,
            )
        )
        await mark_monitor_down(session, monitor, _NOW)
        event = await session.scalar(
            select(Event).where(
                Event.monitor_id == monitor.id,
                Event.workspace_id == created.workspace.id,
                Event.type == "monitor.down",
            )
        )
        assert event is not None
        event_id = event.id
        await session.commit()

    async with session_factory() as session:
        queued = await enqueue_one(session, _NOW)
        assert queued is not None
        assert queued.id == event_id
        await session.commit()

    transport = _FakeTransport(status_code=401)
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1
        await send(message, channel, transport)

    async with session_factory() as session:
        note = await deliver_one(session, _NOW, sender=sender)
        assert note is not None
        await session.commit()
        note_id = note.id

    async with session_factory() as session:
        stored = await session.get(Notification, note_id)
        assert stored is not None
        assert stored.status == "failed"
        assert stored.attempt_count == 1
        assert stored.next_attempt_at is None
        assert stored.last_error == "HTTP 401"
        assert _SERVER not in stored.last_error
        assert _TOPIC not in stored.last_error

    async with session_factory() as session:
        again = await deliver_one(
            session,
            _NOW + timedelta(minutes=30),
            sender=sender,
        )
        assert again is None
        await session.rollback()

    assert calls == 1
    assert len(transport.requests) == 1
    assert transport.requests[0]["url"] == _POST_URL
    assert transport.requests[0]["headers"] == {}


async def test_free_plan_includes_ntfy_after_upgrade() -> None:
    async with session_factory() as session:
        plans = list(await session.scalars(select(Plan)))
        stored = {plan.code: list(plan.allowed_channels) for plan in plans}
    assert stored["free"] == [
        "email",
        "slack",
        "telegram",
        "webhook",
        "discord",
        "ntfy",
    ]
    assert "ntfy" in stored["pro"]
    assert "ntfy" in stored["agency"]
