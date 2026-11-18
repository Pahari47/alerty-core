"""Discord incoming webhooks. The transport fake never dials out."""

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

from alertify.channels import deliver_test_alert
from alertify.db.models.delivery import Channel
from alertify.db.models.plan import Plan
from alertify.db.session import session_factory
from alertify.notifications import send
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
_OCCURRED = datetime(2026, 3, 13, 15, 4, tzinfo=UTC)
_MONITOR_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_WORKSPACE_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
_DISCORD_URL = "https://discord.com/api/webhooks/111/secret-discord-token"
_SLACK_URL = "https://hooks.slack.com/services/T00/B00/secret"
_TEST_TEXT = "Alerty test alert."
_RUNBOOK = "Restart the backup job"
_BODY = "disk full on the client host"
_WITHOUT_DISCORD = ["email", "slack", "telegram", "webhook"]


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
        raise AssertionError("Discord does not send mail")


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
        name="Discord",
        type="discord",
        config=config,
        enabled=True,
    )


def _slack(config: dict[str, Any]) -> Channel:
    return Channel(
        workspace_id=_WORKSPACE_ID,
        name="Slack",
        type="slack",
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


async def test_discord_test_send_posts_the_sentence_and_hides_the_url(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _signup(client, email="discord-test@example.com")
    created = await client.post(
        "/v1/channels",
        json={
            "name": "Ops discord",
            "type": "discord",
            "config": {"webhook_url": f"  {_DISCORD_URL}  ", "note": "drop me"},
        },
    )
    assert created.status_code == 201
    assert created.json()["config"] == {"webhook_url": _DISCORD_URL}
    channel_id = uuid.UUID(created.json()["id"])

    transport = _FakeTransport()
    async with session_factory() as session:
        channel = await session.get(Channel, channel_id)
        assert channel is not None
        assert dict(channel.config) == {"webhook_url": _DISCORD_URL}
        with caplog.at_level(logging.DEBUG):
            await deliver_test_alert(channel, transport)

    assert transport.requests == [
        {
            "method": "POST",
            "url": _DISCORD_URL,
            "json": {"content": _TEST_TEXT},
            "headers": {},
        }
    ]
    assert len(_TEST_TEXT) < 2000
    assert _DISCORD_URL not in caplog.text
    assert "secret-discord-token" not in caplog.text
    assert "discord.com" not in caplog.text


async def test_discord_alert_posts_the_same_text_slack_sends() -> None:
    down = _message(body=_BODY, description=_RUNBOOK)
    discord = _FakeTransport()
    slack = _FakeTransport()
    await send(down, _channel({"webhook_url": _DISCORD_URL}), discord)
    await send(down, _slack({"webhook_url": _SLACK_URL}), slack)
    assert discord.requests[0]["method"] == "POST"
    assert discord.requests[0]["url"] == _DISCORD_URL
    content = discord.requests[0]["json"]["content"]
    assert content == slack.requests[0]["json"]["text"]
    assert content == down.text
    assert "Nightly backup" in content
    assert f"Runbook: {_RUNBOOK}" in content
    assert _BODY in content

    recovered = _message("monitor.recovered")
    recovery = _FakeTransport()
    await send(recovered, _channel({"webhook_url": _DISCORD_URL}), recovery)
    assert recovery.requests[0]["json"] == {"content": recovered.text}
    assert recovered.text.startswith("Nightly backup has recovered.")


async def test_discord_cuts_content_longer_than_2000_without_an_ellipsis() -> None:
    line = _message().text
    exact = _message(body="y" * (2000 - len(line) - 2))
    assert len(exact.text) == 2000
    fitting = _FakeTransport()
    await send(exact, _channel({"webhook_url": _DISCORD_URL}), fitting)
    assert fitting.requests[0]["json"]["content"] == exact.text

    long = _message(body="x" * 3000, description=_RUNBOOK)
    assert len(long.text) > 2000
    discord = _FakeTransport()
    slack = _FakeTransport()
    await send(long, _channel({"webhook_url": _DISCORD_URL}), discord)
    await send(long, _slack({"webhook_url": _SLACK_URL}), slack)
    content = discord.requests[0]["json"]["content"]
    assert content == long.text[:2000]
    assert content == slack.requests[0]["json"]["text"][:2000]
    assert len(content) == 2000
    assert content.startswith("Nightly backup is down.")
    assert not content.endswith("...")


async def test_non_https_discord_url_is_rejected_and_stores_nothing(
    client: AsyncClient,
) -> None:
    await _signup(client, email="discord-http@example.com")
    before = await _count_channels()
    rejected = await client.post(
        "/v1/channels",
        json={
            "name": "Ops discord",
            "type": "discord",
            "config": {"webhook_url": "http://discord.com/api/webhooks/111/secret"},
        },
    )
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "Invalid channel config"}
    assert await _count_channels() == before


async def test_plan_without_discord_rejects_create(client: AsyncClient) -> None:
    await _signup(client, email="discord-plan@example.com")
    created = await client.post(
        "/v1/channels",
        json={
            "name": "Ops discord",
            "type": "discord",
            "config": {"webhook_url": _DISCORD_URL},
        },
    )
    assert created.status_code == 201
    channel_id = created.json()["id"]
    before = await _count_channels()

    async with _changed_plan(allowed_channels=_WITHOUT_DISCORD):
        rejected = await client.post(
            "/v1/channels",
            json={
                "name": "Other discord",
                "type": "discord",
                "config": {"webhook_url": _DISCORD_URL},
            },
        )
        assert rejected.status_code == 400
        assert rejected.json() == {"detail": "Plan does not allow discord channels."}
        assert await _count_channels() == before

        renamed = await client.patch(
            f"/v1/channels/{channel_id}",
            json={"name": "Still discord"},
        )
        assert renamed.status_code == 200
        assert renamed.json()["name"] == "Still discord"
        assert renamed.json()["type"] == "discord"

        calls: list[uuid.UUID] = []

        async def sender(channel: Channel) -> None:
            calls.append(channel.id)

        app.dependency_overrides[get_test_sender] = lambda: sender
        tested = await client.post(f"/v1/channels/{channel_id}/test")
        assert tested.status_code == 204
        assert calls == [uuid.UUID(channel_id)]


async def test_free_plan_includes_discord_after_upgrade() -> None:
    async with session_factory() as session:
        plans = list(await session.scalars(select(Plan)))
        stored = [(plan.code, list(plan.allowed_channels)) for plan in plans]
    assert stored
    free = [channels for code, channels in stored if code == "free"]
    assert free == [["email", "slack", "telegram", "webhook", "discord", "ntfy", "pagerduty", "msteams", "apprise"]]
    for code, channels in stored:
        if code != "free":
            assert "discord" not in channels
