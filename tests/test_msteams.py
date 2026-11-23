"""Microsoft Teams incoming webhooks. The transport fake never dials out."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from alertify.channels import deliver_test_alert
from alertify.db.models.delivery import Channel
from alertify.db.models.identity import Workspace
from alertify.db.models.plan import Plan
from alertify.db.session import session_factory
from alertify.notifications import send
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import AlertMessage
from services.api.main import app
from tests.conftest import confirm_signup
from services.api.routers.channels import get_test_sender

UTC = timezone.utc
_PASSWORD = "correct-horse"
_FREE_PLAN_ID = uuid.UUID("b7c1e4a0-6d28-4f5a-9c31-0a8e2f6d4b17")
_PRO_PLAN_ID = uuid.UUID("c4e8a1d0-7b39-4f6a-8d12-1b9e3a7c5d28")
_OCCURRED = datetime(2026, 3, 13, 15, 4, tzinfo=UTC)
_MONITOR_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_WORKSPACE_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
_TEAMS_URL = "https://outlook.office.com/webhook/secret-msteams-token"
_SLACK_URL = "https://hooks.slack.com/services/T00/B00/secret"
_TEST_TEXT = "Alerty test alert."
_RUNBOOK = "Restart the backup job"
_BODY = "disk full on the client host"
_TEXT_LIMIT = 20000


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
        raise AssertionError("Microsoft Teams does not send mail")


def _card(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": [{"type": "TextBlock", "text": text, "wrap": True}],
                },
            }
        ],
    }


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
        name="Teams",
        type="msteams",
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


async def test_msteams_test_send_posts_the_card_and_hides_the_url(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    signed_up = await _signup(client, email="msteams-test@example.com")
    await _set_plan(uuid.UUID(str(signed_up["workspace"]["id"])), _PRO_PLAN_ID)
    created = await client.post(
        "/v1/channels",
        json={
            "name": "Ops teams",
            "type": "msteams",
            "config": {"webhook_url": f"  {_TEAMS_URL}  ", "note": "drop me"},
        },
    )
    assert created.status_code == 201
    assert created.json()["config"] == {"webhook_url": _TEAMS_URL}
    channel_id = uuid.UUID(created.json()["id"])

    transport = _FakeTransport()
    async with session_factory() as session:
        channel = await session.get(Channel, channel_id)
        assert channel is not None
        assert dict(channel.config) == {"webhook_url": _TEAMS_URL}
        with caplog.at_level(logging.DEBUG):
            await deliver_test_alert(channel, transport)

    assert len(_TEST_TEXT) < _TEXT_LIMIT
    assert transport.requests == [
        {
            "method": "POST",
            "url": _TEAMS_URL,
            "json": _card(_TEST_TEXT),
            "headers": {},
        }
    ]
    assert _TEAMS_URL not in caplog.text
    assert "secret-msteams-token" not in caplog.text
    assert "outlook.office.com" not in caplog.text


def _alert_card(message: AlertMessage) -> dict[str, Any]:
    body: list[dict[str, Any]] = [
        {
            "type": "TextBlock",
            "text": message.subject,
            "wrap": True,
            "weight": "Bolder",
            "color": "Attention" if message.kind == "down" else "Good",
        },
        {
            "type": "FactSet",
            "facts": [{"title": "Time", "value": message.occurred_stamp}],
        },
    ]
    if message.description:
        body.append({"type": "TextBlock", "text": f"Runbook: {message.description}", "wrap": True})
    if message.body:
        body.append({"type": "TextBlock", "text": message.body, "wrap": True})
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": body,
                },
            }
        ],
    }


async def test_msteams_alert_posts_a_card() -> None:
    down = _message(body=_BODY, description=_RUNBOOK)
    teams = _FakeTransport()
    await send(down, _channel({"webhook_url": _TEAMS_URL}), teams)
    assert teams.requests[0]["method"] == "POST"
    assert teams.requests[0]["url"] == _TEAMS_URL
    assert teams.requests[0]["json"] == _alert_card(down)

    recovered = _message("monitor.recovered")
    recovery = _FakeTransport()
    await send(recovered, _channel({"webhook_url": _TEAMS_URL}), recovery)
    assert recovery.requests[0]["json"] == _alert_card(recovered)
    title = recovery.requests[0]["json"]["attachments"][0]["content"]["body"][0]
    assert title["text"] == "Recovered: Nightly backup"
    assert title["color"] == "Good"


async def test_msteams_cuts_text_longer_than_20000_without_an_ellipsis() -> None:
    fitting = _FakeTransport()
    exact = _message(body="y" * _TEXT_LIMIT)
    await send(exact, _channel({"webhook_url": _TEAMS_URL}), fitting)
    exact_body = fitting.requests[0]["json"]["attachments"][0]["content"]["body"]
    assert exact_body[-1]["text"] == "y" * _TEXT_LIMIT

    long = _message(body="x" * 25000, description=_RUNBOOK)
    joined = f"Runbook: {_RUNBOOK}\n\n{'x' * 25000}"
    assert len(joined) > _TEXT_LIMIT
    teams = _FakeTransport()
    await send(long, _channel({"webhook_url": _TEAMS_URL}), teams)
    blocks = teams.requests[0]["json"]["attachments"][0]["content"]["body"]
    assert blocks[0]["text"] == "Down: Nightly backup"
    assert blocks[2]["text"] == f"Runbook: {_RUNBOOK}"
    prefix = f"Runbook: {_RUNBOOK}\n\n"
    assert blocks[3]["text"] == joined[len(prefix) : _TEXT_LIMIT]
    posted = f"{blocks[2]['text']}\n\n{blocks[3]['text']}"
    assert posted == joined[:_TEXT_LIMIT]
    assert len(posted) == _TEXT_LIMIT
    assert not blocks[3]["text"].endswith("...")


async def test_non_https_msteams_url_is_rejected_and_stores_nothing(
    client: AsyncClient,
) -> None:
    transport = _FakeTransport()
    with pytest.raises(DeliveryError) as caught:
        await send(
            _message(),
            _channel({"webhook_url": "http://outlook.office.com/webhook/secret"}),
            transport,
        )
    assert caught.value.retryable is False
    assert str(caught.value) == "Invalid channel config"
    assert transport.requests == []

    await _signup(client, email="msteams-http@example.com")
    before = await _count_channels()
    rejected = await client.post(
        "/v1/channels",
        json={
            "name": "Ops teams",
            "type": "msteams",
            "config": {"webhook_url": "http://outlook.office.com/webhook/secret"},
        },
    )
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "Invalid channel config"}
    assert await _count_channels() == before


async def test_plan_without_msteams_rejects_create(client: AsyncClient) -> None:
    signed_up = await _signup(client, email="msteams-plan@example.com")
    workspace_id = uuid.UUID(str(signed_up["workspace"]["id"]))
    await _set_plan(workspace_id, _PRO_PLAN_ID)
    created = await client.post(
        "/v1/channels",
        json={
            "name": "Ops teams",
            "type": "msteams",
            "config": {"webhook_url": _TEAMS_URL},
        },
    )
    assert created.status_code == 201
    channel_id = created.json()["id"]
    before = await _count_channels()

    await _set_plan(workspace_id, _FREE_PLAN_ID)
    rejected = await client.post(
        "/v1/channels",
        json={
            "name": "Other teams",
            "type": "msteams",
            "config": {"webhook_url": _TEAMS_URL},
        },
    )
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "Plan does not allow msteams channels."}
    assert await _count_channels() == before

    renamed = await client.patch(
        f"/v1/channels/{channel_id}",
        json={"name": "Still teams"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Still teams"
    assert renamed.json()["type"] == "msteams"

    calls: list[uuid.UUID] = []

    async def sender(channel: Channel) -> None:
        calls.append(channel.id)

    app.dependency_overrides[get_test_sender] = lambda: sender
    tested = await client.post(f"/v1/channels/{channel_id}/test")
    assert tested.status_code == 204
    assert calls == [uuid.UUID(channel_id)]


async def test_free_plan_excludes_msteams() -> None:
    async with session_factory() as session:
        plans = list(await session.scalars(select(Plan)))
        stored = {plan.code: list(plan.allowed_channels) for plan in plans}
    assert "msteams" not in stored["free"]
    assert "msteams" in stored["pro"]
    assert "msteams" in stored["agency"]
