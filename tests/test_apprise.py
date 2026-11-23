"""Apprise URLs. The library stand-in never dials out."""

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
from alertify.db.models.delivery import Channel, Event, Notification
from alertify.db.models.identity import Workspace
from alertify.db.models.plan import Plan
from alertify.db.session import session_factory
from alertify.monitors import create_monitor
from alertify.monitors.status import mark_monitor_down
from alertify.notifications import deliver_one, enqueue_one, send
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import AlertMessage
from tests.conftest import confirm_signup, disable_default_email_channel

UTC = timezone.utc
_PASSWORD = "correct-horse"
_FREE_PLAN_ID = uuid.UUID("b7c1e4a0-6d28-4f5a-9c31-0a8e2f6d4b17")
_PRO_PLAN_ID = uuid.UUID("c4e8a1d0-7b39-4f6a-8d12-1b9e3a7c5d28")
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
_URL = "signal://secret-apprise-token"
_TEST_TEXT = "Alerty test alert."
_RUNBOOK = "Restart the backup job"
_BODY = "disk full on the client host"
_WITHOUT_APPRISE = [
    "email",
    "slack",
    "telegram",
    "webhook",
    "discord",
    "ntfy",
    "pagerduty",
    "msteams",
]
_NOTIFY_FAILED = "Apprise notification failed"


class _Calls:
    """What the stand-in accepted and sent."""

    def __init__(self) -> None:
        self.add_result = True
        self.notify_result = True
        self.added: list[str] = []
        self.notifications: list[dict[str, str]] = []


class _Transport:
    """The dispatcher still passes a transport. Apprise must not use it."""

    async def request(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Apprise does not use the HTTP transport")

    async def send_mail(self, **kwargs: Any) -> None:
        raise AssertionError("Apprise does not send mail")


@pytest.fixture(autouse=True)
def apprise_calls(monkeypatch: pytest.MonkeyPatch) -> _Calls:
    """Replace apprise.Apprise for every test in this module."""
    calls = _Calls()

    class _FakeApprise:
        def add(self, services: str) -> bool:
            logging.getLogger("apprise").error("Could not load URL: %s", services)
            logging.getLogger("apprise.plugins").error("Could not load URL: %s", services)
            calls.added.append(services)
            return calls.add_result

        def notify(self, *, title: str, body: str) -> bool:
            logging.getLogger("apprise").error("Notify failed for %s", _URL)
            logging.getLogger("apprise.plugins").error("Notify failed for %s", _URL)
            calls.notifications.append({"title": title, "body": body})
            return calls.notify_result

    monkeypatch.setattr("alertify.notifications.channels.apprise.Apprise", _FakeApprise)
    return calls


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
        name="Apprise",
        type="apprise",
        config=config,
        enabled=True,
    )


async def _signup(client: AsyncClient, *, email: str) -> dict[str, object]:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    return await confirm_signup(client, email)


async def _set_plan(workspace_id: uuid.UUID, plan_id: uuid.UUID) -> None:
    async with session_factory() as session:
        workspace = await session.get(Workspace, workspace_id)
        assert workspace is not None
        workspace.plan_id = plan_id
        await session.commit()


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


def _url_hidden(text: str) -> None:
    assert _URL not in text
    assert "secret-apprise-token" not in text


async def test_create_stores_the_url_and_the_test_route_notifies(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
    apprise_calls: _Calls,
) -> None:
    signed_up = await _signup(client, email="apprise-test@example.com")
    await _set_plan(uuid.UUID(str(signed_up["workspace"]["id"])), _PRO_PLAN_ID)
    with caplog.at_level(logging.DEBUG):
        created = await client.post(
            "/v1/channels",
            json={
                "name": "Ops apprise",
                "type": "apprise",
                "config": {"url": f"  {_URL}  ", "note": "drop me"},
            },
        )
        assert created.status_code == 201
        assert created.json()["config"] == {"url": _URL}
        channel_id = created.json()["id"]

        tested = await client.post(f"/v1/channels/{channel_id}/test")
        assert tested.status_code == 204

    async with session_factory() as session:
        channel = await session.get(Channel, uuid.UUID(channel_id))
        assert channel is not None
        assert dict(channel.config) == {"url": _URL}

    assert apprise_calls.added == [_URL, _URL]
    assert apprise_calls.notifications == [{"title": _TEST_TEXT, "body": _TEST_TEXT}]
    _url_hidden(caplog.text)


async def test_down_and_recovery_use_the_email_text(apprise_calls: _Calls) -> None:
    down = _message(body=_BODY, description=_RUNBOOK)
    await send(down, _channel({"url": _URL}), _Transport())
    assert apprise_calls.notifications[0] == {"title": down.subject, "body": down.text}
    assert down.subject == "Down: Nightly backup"
    assert "Nightly backup" in down.text
    assert f"Runbook: {_RUNBOOK}" in down.text
    assert _BODY in down.text

    recovered = _message("monitor.recovered")
    await send(recovered, _channel({"url": _URL}), _Transport())
    assert apprise_calls.notifications[1]["title"] == recovered.subject
    assert recovered.subject == "Recovered: Nightly backup"
    assert apprise_calls.notifications[1]["body"] == recovered.text


async def test_rejected_url_is_invalid_config_and_stores_nothing(
    client: AsyncClient,
    apprise_calls: _Calls,
) -> None:
    apprise_calls.add_result = False
    with pytest.raises(DeliveryError) as caught:
        await send(_message(), _channel({"url": _URL}), _Transport())
    assert caught.value.retryable is False
    assert str(caught.value) == "Invalid channel config"
    _url_hidden(str(caught.value))
    assert apprise_calls.notifications == []

    await _signup(client, email="apprise-bad@example.com")
    before = await _count_channels()
    rejected = await client.post(
        "/v1/channels",
        json={"name": "Ops apprise", "type": "apprise", "config": {"url": _URL}},
    )
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "Invalid channel config"}
    assert await _count_channels() == before


async def test_notify_false_fails_the_notification_on_the_first_attempt(
    apprise_calls: _Calls,
) -> None:
    apprise_calls.notify_result = False
    with pytest.raises(DeliveryError) as caught:
        await send(_message(), _channel({"url": _URL}), _Transport())
    assert caught.value.retryable is False
    assert str(caught.value) == _NOTIFY_FAILED
    _url_hidden(str(caught.value))

    async with session_factory() as session:
        created = await signup(session, "Ada", "apprise-fail@example.com", _PASSWORD)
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
                name="Apprise",
                type="apprise",
                config={"url": _URL},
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

    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1
        await send(message, channel, _Transport())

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
        assert stored.last_error == _NOTIFY_FAILED
        _url_hidden(stored.last_error)

    async with session_factory() as session:
        again = await deliver_one(
            session,
            _NOW + timedelta(minutes=30),
            sender=sender,
        )
        assert again is None
        await session.rollback()

    assert calls == 1


@pytest.mark.parametrize("channel_type", ["signal", "matrix", "gotify"])
async def test_separate_service_types_are_rejected(
    client: AsyncClient,
    channel_type: str,
) -> None:
    await _signup(client, email=f"{channel_type}@example.com")
    before = await _count_channels()
    rejected = await client.post(
        "/v1/channels",
        json={"name": channel_type, "type": channel_type, "config": {"url": _URL}},
    )
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "Invalid channel type"}
    assert await _count_channels() == before


async def test_plan_without_apprise_rejects_create(client: AsyncClient) -> None:
    await _signup(client, email="apprise-plan@example.com")
    before = await _count_channels()
    async with _changed_plan(allowed_channels=_WITHOUT_APPRISE):
        rejected = await client.post(
            "/v1/channels",
            json={"name": "Ops apprise", "type": "apprise", "config": {"url": _URL}},
        )
        assert rejected.status_code == 400
        assert rejected.json() == {"detail": "Plan does not allow apprise channels."}
        assert await _count_channels() == before


async def test_free_plan_excludes_apprise() -> None:
    async with session_factory() as session:
        plans = list(await session.scalars(select(Plan)))
        stored = {plan.code: list(plan.allowed_channels) for plan in plans}
    assert "apprise" not in stored["free"]
    assert "apprise" in stored["pro"]
    assert "apprise" in stored["agency"]
