"""PagerDuty Events API v2. The transport fake never dials out."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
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
_LATER = datetime(2026, 3, 13, 16, 0, tzinfo=UTC)
_OCCURRED = datetime(2026, 3, 13, 15, 4, tzinfo=UTC)
_MONITOR_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_WORKSPACE_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
_ENQUEUE_URL = "https://events.pagerduty.com/v2/enqueue"
_KEY = "pd_integration_key_secret"
_TEST_TEXT = "Alerty test alert."
_RUNBOOK = "Restart the backup job"
_BODY = "disk full on the client host"
_WITHOUT_PAGERDUTY = ["email", "slack", "telegram", "webhook", "discord", "ntfy"]
_STORED = {"integration_key": _KEY}


class _FakeTransport:
    """Records channel calls. It never dials out."""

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
            {
                "method": method,
                "url": url,
                "json": json,
                "headers": dict(headers or {}),
            }
        )
        return type("Response", (), {"status_code": 200})()

    async def send_mail(self, **kwargs: Any) -> None:
        raise AssertionError("pagerduty does not send mail")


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
        id=uuid.uuid4(),
        workspace_id=_WORKSPACE_ID,
        name="pagerduty",
        type="pagerduty",
        config=config,
        enabled=True,
    )


async def _signup(client: AsyncClient, *, email: str) -> None:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201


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


async def test_pagerduty_test_send_posts_a_trigger_and_hides_the_key(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _signup(client, email="pagerduty-test@example.com")
    created = await client.post(
        "/v1/channels",
        json={
            "name": "Ops pagerduty",
            "type": "pagerduty",
            "config": {"integration_key": _KEY, "note": "drop me"},
        },
    )
    assert created.status_code == 201
    assert created.json()["config"] == _STORED
    channel_id = uuid.UUID(created.json()["id"])

    transport = _FakeTransport()
    async with session_factory() as session:
        channel = await session.get(Channel, channel_id)
        assert channel is not None
        assert dict(channel.config) == _STORED
        with caplog.at_level(logging.DEBUG):
            await deliver_test_alert(channel, transport)

    assert transport.requests == [
        {
            "method": "POST",
            "url": _ENQUEUE_URL,
            "json": {
                "routing_key": _KEY,
                "event_action": "trigger",
                "dedup_key": f"alerty-test-{channel_id}",
                "payload": {
                    "summary": _TEST_TEXT,
                    "source": "alerty",
                    "severity": "info",
                    "custom_details": {"message": _TEST_TEXT},
                },
            },
            "headers": {},
        }
    ]
    assert _KEY not in caplog.text


async def test_pagerduty_down_alert_triggers_with_the_monitor_id() -> None:
    down = _message(body=_BODY, description=_RUNBOOK)
    transport = _FakeTransport()
    await send(down, _channel(_STORED), transport)
    assert down.kind == "down"
    assert down.dedup_key == str(_MONITOR_ID)
    assert down.subject == "Nightly backup is down."
    assert transport.requests == [
        {
            "method": "POST",
            "url": _ENQUEUE_URL,
            "json": {
                "routing_key": _KEY,
                "event_action": "trigger",
                "dedup_key": str(_MONITOR_ID),
                "payload": {
                    "summary": "Nightly backup is down.",
                    "source": "alerty",
                    "severity": "critical",
                    "custom_details": {"message": down.text},
                },
            },
            "headers": {},
        }
    ]
    posted = transport.requests[0]["json"]["payload"]["custom_details"]["message"]
    assert f"Runbook: {_RUNBOOK}" in posted
    assert _BODY in posted


async def test_pagerduty_recovery_resolves_with_the_same_dedup_key() -> None:
    recovered = _message("monitor.recovered", body=_BODY, description=_RUNBOOK)
    transport = _FakeTransport()
    await send(recovered, _channel(_STORED), transport)
    assert recovered.kind == "recovered"
    assert recovered.dedup_key == str(_MONITOR_ID)
    assert transport.requests == [
        {
            "method": "POST",
            "url": _ENQUEUE_URL,
            "json": {
                "routing_key": _KEY,
                "event_action": "resolve",
                "dedup_key": str(_MONITOR_ID),
            },
            "headers": {},
        }
    ]
    assert "payload" not in transport.requests[0]["json"]


async def test_pagerduty_cuts_custom_details_on_a_code_point() -> None:
    line = _message().text
    glue = f"{line}\n\n"
    emoji = "😀"
    assert len(emoji.encode("utf-8")) == 4
    pad = 1022 - len(glue.encode("utf-8"))
    assert pad > 0
    long = _message(body=("n" * pad) + emoji + "more")
    raw = long.text.encode("utf-8")
    assert len(raw) > 1024
    assert raw[1022:1026] == emoji.encode("utf-8")

    transport = _FakeTransport()
    await send(long, _channel(_STORED), transport)
    posted = transport.requests[0]["json"]["payload"]["custom_details"]["message"]
    assert isinstance(posted, str)
    posted_bytes = posted.encode("utf-8")
    assert len(posted_bytes) <= 1024
    assert len(posted_bytes) == 1022
    assert posted.startswith("Nightly backup is down.")
    assert raw.startswith(posted_bytes)
    assert not posted.endswith("...")
    assert emoji not in posted


async def test_marking_an_already_down_monitor_down_enqueues_one_trigger() -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "pagerduty-down@example.com", _PASSWORD)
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
        channel = Channel(
            workspace_id=created.workspace.id,
            name="pagerduty",
            type="pagerduty",
            config=_STORED,
            enabled=True,
        )
        session.add(channel)
        await session.flush()
        await mark_monitor_down(session, monitor, _NOW)
        await mark_monitor_down(session, monitor, _LATER)
        await session.commit()
        monitor_id = monitor.id
        workspace_id = created.workspace.id
        channel_id = channel.id

    async with session_factory() as session:
        events = (
            await session.scalars(
                select(Event).where(
                    Event.monitor_id == monitor_id,
                    Event.workspace_id == workspace_id,
                    Event.type == "monitor.down",
                )
            )
        ).all()
    assert len(events) == 1
    event_id = events[0].id

    async with session_factory() as session:
        queued = await enqueue_one(session, _LATER)
        assert queued is not None
        assert queued.id == event_id
        await session.commit()

    async with session_factory() as session:
        notes = (
            await session.scalars(
                select(Notification).where(
                    Notification.event_id == event_id,
                    Notification.workspace_id == workspace_id,
                )
            )
        ).all()
    assert len(notes) == 1
    assert notes[0].channel_id == channel_id

    async with session_factory() as session:
        again = await enqueue_one(session, _LATER)
        assert again is None
        await session.rollback()

    transport = _FakeTransport()

    async def sender(message: AlertMessage, channel: Channel) -> None:
        await send(message, channel, transport)

    async with session_factory() as session:
        delivered = await deliver_one(session, _LATER, sender=sender)
        assert delivered is not None
        await session.commit()

    assert len(transport.requests) == 1
    assert transport.requests[0]["url"] == _ENQUEUE_URL
    assert transport.requests[0]["json"]["event_action"] == "trigger"
    assert transport.requests[0]["json"]["dedup_key"] == str(monitor_id)
    assert transport.requests[0]["json"]["routing_key"] == _KEY

    async with session_factory() as session:
        second = await deliver_one(session, _LATER, sender=sender)
        assert second is None
        await session.rollback()
    assert len(transport.requests) == 1


async def test_bad_integration_key_is_rejected_and_stores_nothing(
    client: AsyncClient,
) -> None:
    await _signup(client, email="pagerduty-invalid@example.com")
    before = await _count_channels()
    rejected = [
        {},
        {"integration_key": ""},
        {"integration_key": " "},
        {"integration_key": "bad key"},
        {"integration_key": "x" * 65},
        {"integration_key": None},
        {"integration_key": 12},
        {"note": _KEY},
    ]
    for config in rejected:
        response = await client.post(
            "/v1/channels",
            json={"name": "Ops pagerduty", "type": "pagerduty", "config": config},
        )
        assert response.status_code == 400, config
        assert response.json() == {"detail": "Invalid channel config"}
    assert await _count_channels() == before


async def test_plan_without_pagerduty_rejects_create(client: AsyncClient) -> None:
    await _signup(client, email="pagerduty-plan@example.com")
    created = await client.post(
        "/v1/channels",
        json={"name": "Ops pagerduty", "type": "pagerduty", "config": _STORED},
    )
    assert created.status_code == 201
    channel_id = created.json()["id"]
    before = await _count_channels()

    async with _changed_plan(allowed_channels=_WITHOUT_PAGERDUTY):
        rejected = await client.post(
            "/v1/channels",
            json={"name": "Other pagerduty", "type": "pagerduty", "config": _STORED},
        )
        assert rejected.status_code == 400
        assert rejected.json() == {"detail": "Plan does not allow pagerduty channels."}
        assert await _count_channels() == before

        renamed = await client.patch(
            f"/v1/channels/{channel_id}",
            json={"name": "Still pagerduty"},
        )
        assert renamed.status_code == 200
        assert renamed.json()["name"] == "Still pagerduty"
        assert renamed.json()["type"] == "pagerduty"

        calls: list[uuid.UUID] = []

        async def sender(channel: Channel) -> None:
            calls.append(channel.id)

        app.dependency_overrides[get_test_sender] = lambda: sender
        tested = await client.post(f"/v1/channels/{channel_id}/test")
        assert tested.status_code == 204
        assert calls == [uuid.UUID(channel_id)]


async def test_free_plan_includes_pagerduty_after_upgrade() -> None:
    async with session_factory() as session:
        plans = list(await session.scalars(select(Plan)))
        stored = [(plan.code, list(plan.allowed_channels)) for plan in plans]
    assert stored
    free = [channels for code, channels in stored if code == "free"]
    assert free == [["email", "slack", "telegram", "webhook", "discord", "ntfy", "pagerduty", "msteams", "apprise"]]
    for code, channels in stored:
        if code != "free":
            assert "pagerduty" not in channels
