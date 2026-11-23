"""Discord webhooks and the bot connect flow. Fakes never dial discord.com."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from alertify.auth.errors import InvalidToken
from alertify.auth.tokens import issue_token, read_user_id
from alertify.channels import deliver_test_alert
from alertify.config import settings
from alertify.db.models.delivery import Channel
from alertify.db.models.discord import DiscordInstall
from alertify.db.models.plan import Plan
from alertify.db.session import session_factory
from alertify.discord.client import DiscordHttpResult, HttpxDiscordClient, open_client
from alertify.discord.service import clear_application_id_cache
from alertify.discord.state import read_discord_state, sign_discord_state
from alertify.notifications import send
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import AlertMessage
from services.api.deps import get_discord_client
from services.api.main import app
from tests.conftest import confirm_signup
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
_BOT_TOKEN = "test-discord-bot-token"
_APP_ID = "1573305221621219469"
_OTHER_SECRET = "another-test-secret-not-the-auth-one"
_GUILD = "1573305221621219469"
_GUILD_ALT = "1573305221621219471"
_CHANNEL = "1573305221621219470"
_REDIRECT = "http://localhost:8000/v1/discord/callback"
_ORIGIN = "http://localhost:3000"
_USER_AGENT = "Alerty (https://alerty.in, 1.0)"
_RUNBOOK = "Restart the backup job"
_BODY = "disk full on the client host"
_WITHOUT_DISCORD = ["email", "slack", "telegram", "webhook"]


class _FakeTransport:
    """Records channel calls. It never dials out."""

    def __init__(self, status_code: int = 200) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status_code = status_code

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


@pytest.fixture(autouse=True)
def _discord_settings() -> Iterator[None]:
    """Use a fake bot token so a developer .env token is never read or logged."""
    saved = (
        settings.discord_token,
        settings.discord_client_id,
        settings.discord_redirect_uri,
        settings.frontend_origin,
    )
    settings.discord_token = _BOT_TOKEN
    settings.discord_client_id = _APP_ID
    settings.discord_redirect_uri = _REDIRECT
    settings.frontend_origin = _ORIGIN
    clear_application_id_cache()
    yield
    (
        settings.discord_token,
        settings.discord_client_id,
        settings.discord_redirect_uri,
        settings.frontend_origin,
    ) = saved
    clear_application_id_cache()


@pytest.fixture
def discord_api() -> Iterator[FakeDiscord]:
    fake = FakeDiscord()
    app.dependency_overrides[get_discord_client] = lambda: fake
    yield fake


class FakeDiscord:
    """Records Discord API paths. It does not keep the bot token."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.used_test_token = False
        self.application = DiscordHttpResult(200, {"id": _APP_ID})
        self.guilds: dict[str, DiscordHttpResult] = {}
        self.channels: dict[str, DiscordHttpResult] = {}

    async def get(self, path: str, *, token: str) -> DiscordHttpResult:
        self.calls.append(path)
        self.used_test_token = self.used_test_token or token == _BOT_TOKEN
        if path == "/oauth2/applications/@me":
            return self.application
        if path.endswith("/channels"):
            guild_id = path[len("/guilds/") : -len("/channels")]
            return self.channels.get(guild_id, DiscordHttpResult(404, None))
        if path.startswith("/guilds/"):
            guild_id = path[len("/guilds/") :]
            return self.guilds.get(guild_id, DiscordHttpResult(404, None))
        return DiscordHttpResult(500, None)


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


async def test_discord_alert_posts_an_embed() -> None:
    down = _message(body=_BODY, description=_RUNBOOK)
    discord = _FakeTransport()
    await send(down, _channel({"webhook_url": _DISCORD_URL}), discord)
    assert discord.requests[0]["method"] == "POST"
    assert discord.requests[0]["url"] == _DISCORD_URL
    assert discord.requests[0]["json"] == {
        "content": "Down: Nightly backup",
        "embeds": [
            {
                "title": "Down: Nightly backup",
                "description": f"Runbook: {_RUNBOOK}\n\nLast ping:\n{_BODY}",
                "color": 0xC0392B,
                "fields": [
                    {"name": "Time", "value": "2026-03-13 15:04:00 UTC", "inline": True},
                ],
            }
        ],
    }

    recovered = _message("monitor.recovered")
    recovery = _FakeTransport()
    await send(recovered, _channel({"webhook_url": _DISCORD_URL}), recovery)
    assert recovery.requests[0]["json"] == {
        "content": "Recovered: Nightly backup",
        "embeds": [
            {
                "title": "Recovered: Nightly backup",
                "color": 0x217646,
                "fields": [
                    {"name": "Time", "value": "2026-03-13 15:04:00 UTC", "inline": True},
                ],
            }
        ],
    }


async def test_discord_cuts_the_embed_description_at_4096_without_an_ellipsis() -> None:
    long = _message(body="x" * 5000, description=_RUNBOOK)
    full = f"Runbook: {_RUNBOOK}\n\nLast ping:\n{'x' * 5000}"
    assert len(full) > 4096
    discord = _FakeTransport()
    await send(long, _channel({"webhook_url": _DISCORD_URL}), discord)
    payload = discord.requests[0]["json"]
    assert payload["content"] == "Down: Nightly backup"
    assert len(payload["content"]) < 2000
    description = payload["embeds"][0]["description"]
    assert description == full[:4096]
    assert len(description) == 4096
    assert description.startswith(f"Runbook: {_RUNBOOK}")
    assert not description.endswith("...")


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
        stored = {plan.code: list(plan.allowed_channels) for plan in plans}
    assert stored["free"] == [
        "email",
        "slack",
        "telegram",
        "webhook",
        "discord",
        "ntfy",
    ]
    assert "discord" in stored["pro"]
    assert "discord" in stored["agency"]


def _assert_token_absent(text: str) -> None:
    if _BOT_TOKEN in text:
        raise AssertionError("bot token appeared in logs")


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


async def _connect(client: AsyncClient) -> tuple[str, dict[str, list[str]]]:
    response = await client.get("/v1/discord/connect")
    assert response.status_code == 200
    url = response.json()["url"]
    parts = urlsplit(url)
    assert parts.scheme == "https"
    assert parts.netloc == "discord.com"
    assert parts.path == "/oauth2/authorize"
    return url, _query(url)


async def _install_count() -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(DiscordInstall)) or 0)


def _allow(fake: FakeDiscord, guild_id: str, name: str) -> None:
    fake.guilds[guild_id] = DiscordHttpResult(200, {"id": guild_id, "name": name})


async def test_connect_url_is_signed_and_expires(
    client: AsyncClient,
    discord_api: FakeDiscord,
) -> None:
    await _signup(client, email="discord-connect@example.com")
    _url, query = await _connect(client)
    assert set(query) == {
        "client_id",
        "permissions",
        "integration_type",
        "scope",
        "response_type",
        "redirect_uri",
        "state",
    }
    assert query["client_id"] == [_APP_ID]
    assert query["permissions"] == ["19456"]
    assert query["integration_type"] == ["0"]
    assert query["scope"] == ["bot"]
    assert query["response_type"] == ["code"]
    assert query["redirect_uri"] == [_REDIRECT]
    assert "disable_guild_select" not in query
    assert discord_api.calls == []
    state = query["state"][0]
    assert "." in state
    issued = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    signed = sign_discord_state(
        workspace_id=_WORKSPACE_ID,
        user_id=_MONITOR_ID,
        secret=settings.auth_secret,
        now=issued,
    )
    assert read_discord_state(signed, secret=settings.auth_secret, now=issued + timedelta(minutes=9))
    assert (
        read_discord_state(signed, secret=settings.auth_secret, now=issued + timedelta(minutes=11))
        is None
    )
    assert read_discord_state(signed, secret=_OTHER_SECRET, now=issued) is None
    assert read_discord_state(state, secret=_OTHER_SECRET) is None
    me = await client.get("/v1/auth/me")
    claims = read_discord_state(state, secret=settings.auth_secret)
    assert claims is not None
    assert str(claims.workspace_id) == me.json()["workspace"]["id"]
    assert str(claims.user_id) == me.json()["user"]["id"]
    with pytest.raises(InvalidToken):
        read_user_id(state, secret=settings.auth_secret)
    session_token = issue_token(
        user_id=claims.user_id,
        secret=settings.auth_secret,
        ttl_seconds=600,
    )
    assert read_discord_state(session_token, secret=settings.auth_secret) is None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as bare:
        bare.cookies.set(settings.auth_cookie_name, state)
        rejected = await bare.get("/v1/discord/guilds")
    assert rejected.status_code == 401


async def test_connect_requires_a_configured_bot(
    client: AsyncClient,
    discord_api: FakeDiscord,
) -> None:
    await _signup(client, email="discord-unconfigured@example.com")
    settings.discord_token = ""
    missing = await client.get("/v1/discord/connect")
    assert missing.status_code == 400
    assert missing.json() == {"detail": "Discord is not configured"}
    assert discord_api.calls == []

    settings.discord_token = _BOT_TOKEN
    settings.discord_client_id = ""
    discord_api.application = DiscordHttpResult(503, None)
    failed = await client.get("/v1/discord/connect")
    assert failed.status_code == 400
    assert failed.json() == {"detail": "Discord is not configured"}

    discord_api.application = DiscordHttpResult(200, {"id": "1573305221621219000"})
    clear_application_id_cache()
    first = await client.get("/v1/discord/connect")
    second = await client.get("/v1/discord/connect")
    assert first.status_code == 200
    assert second.status_code == 200
    assert _query(first.json()["url"])["client_id"] == ["1573305221621219000"]
    assert _query(second.json()["url"])["client_id"] == ["1573305221621219000"]
    # The failed lookup is not cached. The successful id is, so the second
    # successful connect does not call Discord again.
    assert discord_api.calls == [
        "/oauth2/applications/@me",
        "/oauth2/applications/@me",
    ]
    assert discord_api.used_test_token is True


async def test_callback_denied_bad_state_and_upsert_are_workspace_scoped(
    client: AsyncClient,
    discord_api: FakeDiscord,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _signup(client, email="discord-callback@example.com")
    settings.frontend_origin = "http://localhost:3000/"
    _url, query = await _connect(client)
    state = query["state"][0]
    code = "oauth-code-must-not-leak"

    with caplog.at_level(logging.DEBUG):
        denied = await client.get(
            "/v1/discord/callback",
            params={"error": "access_denied", "state": state, "code": code, "guild_id": _GUILD},
        )
    assert denied.status_code == 302
    assert denied.headers["location"] == f"{_ORIGIN}/channels?discord=denied"
    assert code not in denied.headers["location"]
    assert await _install_count() == 0

    other_error = await client.get(
        "/v1/discord/callback",
        params={"error": "invalid_scope", "guild_id": _GUILD},
    )
    assert other_error.status_code == 302
    assert other_error.headers["location"] == f"{_ORIGIN}/channels?discord=error"

    bad = await client.get(
        "/v1/discord/callback",
        params={"state": "not-a-state", "guild_id": _GUILD, "code": code},
    )
    assert bad.status_code == 302
    assert bad.headers["location"].endswith("/channels?discord=error")
    assert code not in bad.headers["location"]
    assert discord_api.calls == []

    expired = sign_discord_state(
        workspace_id=uuid.UUID((await client.get("/v1/auth/me")).json()["workspace"]["id"]),
        user_id=uuid.UUID((await client.get("/v1/auth/me")).json()["user"]["id"]),
        secret=settings.auth_secret,
        now=datetime.now(UTC) - timedelta(minutes=11),
    )
    expired_response = await client.get(
        "/v1/discord/callback",
        params={"state": expired, "guild_id": _GUILD},
    )
    assert expired_response.headers["location"].endswith("/channels?discord=error")

    me = (await client.get("/v1/auth/me")).json()
    mismatched = sign_discord_state(
        workspace_id=uuid.uuid4(),
        user_id=uuid.UUID(me["user"]["id"]),
        secret=settings.auth_secret,
    )
    mismatch = await client.get(
        "/v1/discord/callback",
        params={"state": mismatched, "guild_id": _GUILD},
    )
    assert mismatch.headers["location"].endswith("/channels?discord=error")
    assert discord_api.calls == []
    assert await _install_count() == 0

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as bare:
        missing = await bare.get(
            "/v1/discord/callback",
            params={"state": state, "guild_id": _GUILD, "code": code},
        )
    assert missing.status_code == 302
    assert missing.headers["location"].endswith("/channels?discord=error")
    assert missing.status_code != 401

    _allow(discord_api, _GUILD, "  " + ("N" * 120))
    with caplog.at_level(logging.DEBUG):
        connected = await client.get(
            "/v1/discord/callback",
            params={"state": state, "guild_id": _GUILD, "code": code, "permissions": "0"},
        )
    assert connected.status_code == 302
    assert connected.headers["location"] == f"{_ORIGIN}/channels?discord=connected&guild={_GUILD}"
    assert code not in connected.headers["location"]
    assert state not in connected.headers["location"]
    our_logs = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith(("alertify", "services"))
    )
    _assert_token_absent(caplog.text)
    if code in our_logs or state in our_logs:
        raise AssertionError("oauth code or state appeared in application logs")
    assert discord_api.calls == [f"/guilds/{_GUILD}"]
    assert discord_api.used_test_token is True

    async with session_factory() as session:
        row = await session.scalar(select(DiscordInstall))
        assert row is not None
        assert row.guild_id == _GUILD
        assert row.guild_name == "N" * 100
        past = datetime(2020, 1, 1, tzinfo=UTC)
        row.updated_at = past
        await session.commit()
        workspace_id = row.workspace_id

    replay = await client.get(
        "/v1/discord/callback",
        params={"state": state, "guild_id": _GUILD},
    )
    assert replay.headers["location"].endswith("/channels?discord=error")
    _allow(discord_api, _GUILD, "  Renamed guild  ")
    _url, query = await _connect(client)
    again = await client.get(
        "/v1/discord/callback",
        params={"state": query["state"][0], "guild_id": _GUILD},
    )
    assert again.headers["location"].endswith(f"discord=connected&guild={_GUILD}")
    assert await _install_count() == 1
    async with session_factory() as session:
        row = await session.scalar(select(DiscordInstall))
        assert row is not None
        assert row.guild_name == "Renamed guild"
        assert row.updated_at > past
        assert row.workspace_id == workspace_id

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as other:
        await _signup(other, email="discord-other@example.com")
        hidden = await other.get("/v1/discord/guilds")
        assert hidden.status_code == 200
        assert hidden.json() == {"guilds": []}
        before = len(discord_api.calls)
        missing_guild = await other.get(f"/v1/discord/guilds/{_GUILD}/channels")
        assert missing_guild.status_code == 404
        assert missing_guild.json() == {"detail": "Discord server not found"}
        assert len(discord_api.calls) == before

    listed = await client.get("/v1/discord/guilds")
    assert listed.json() == {"guilds": [{"id": _GUILD, "name": "Renamed guild"}]}


async def test_callback_rejects_a_guild_the_bot_cannot_see(
    client: AsyncClient,
    discord_api: FakeDiscord,
) -> None:
    await _signup(client, email="discord-missing-guild@example.com")
    _url, query = await _connect(client)
    state = query["state"][0]
    discord_api.guilds[_GUILD] = DiscordHttpResult(404, None)
    missing = await client.get(
        "/v1/discord/callback",
        params={"state": state, "guild_id": "abc"},
    )
    assert missing.headers["location"].endswith("/channels?discord=error")
    assert discord_api.calls == []
    _url, query = await _connect(client)
    gone = await client.get(
        "/v1/discord/callback",
        params={"state": query["state"][0], "guild_id": _GUILD},
    )
    assert gone.headers["location"].endswith("/channels?discord=error")
    assert discord_api.calls == [f"/guilds/{_GUILD}"]
    assert await _install_count() == 0


async def test_channel_list_filters_type_and_hides_unknown_guilds(
    client: AsyncClient,
    discord_api: FakeDiscord,
) -> None:
    await _signup(client, email="discord-list@example.com")
    _allow(discord_api, _GUILD, "Alpha")
    _allow(discord_api, _GUILD_ALT, "Alpha")
    beta = "100000000000000003"
    _allow(discord_api, beta, "Beta")
    for guild_id in (_GUILD_ALT, _GUILD, beta):
        _url, query = await _connect(client)
        response = await client.get(
            "/v1/discord/callback",
            params={"state": query["state"][0], "guild_id": guild_id},
        )
        assert response.status_code == 302
    listed = await client.get("/v1/discord/guilds")
    assert listed.json() == {
        "guilds": [
            {"id": _GUILD, "name": "Alpha"},
            {"id": _GUILD_ALT, "name": "Alpha"},
            {"id": beta, "name": "Beta"},
        ]
    }
    discord_api.channels[_GUILD] = DiscordHttpResult(
        200,
        [
            {"id": "222222222222222222", "name": "b", "type": 0, "position": 2},
            {"id": "333333333333333333", "name": "voice", "type": 2, "position": 0},
            {"id": "111111111111111111", "name": "b", "type": 0, "position": 1},
            {"id": "444444444444444444", "name": "a", "type": 5, "position": 1},
            {"id": "555555555555555555", "name": "category", "type": 4, "position": 0},
            {"id": "666666666666666666", "name": "c", "type": 0, "position": 1},
            {"id": "777777777777777777", "name": "forum", "type": 15, "position": 0},
        ],
    )
    before = len(discord_api.calls)
    unknown = await client.get("/v1/discord/guilds/100000000000000099/channels")
    assert unknown.status_code == 404
    assert len(discord_api.calls) == before
    not_snowflake = await client.get("/v1/discord/guilds/not-a-guild/channels")
    assert not_snowflake.status_code == 404
    assert len(discord_api.calls) == before

    found = await client.get(f"/v1/discord/guilds/{_GUILD}/channels")
    assert found.status_code == 200
    assert found.json() == {
        "channels": [
            {"id": "444444444444444444", "name": "a"},
            {"id": "111111111111111111", "name": "b"},
            {"id": "666666666666666666", "name": "c"},
            {"id": "222222222222222222", "name": "b"},
        ]
    }
    assert discord_api.calls[-1] == f"/guilds/{_GUILD}/channels"

    discord_api.channels[_GUILD] = DiscordHttpResult(403, {"message": "missing"})
    gone = await client.get(f"/v1/discord/guilds/{_GUILD}/channels")
    assert gone.status_code == 400
    assert gone.json() == {"detail": "Alerty is not in that server."}
    _assert_token_absent(gone.text)

    discord_api.channels[_GUILD] = DiscordHttpResult(500, None)
    unavailable = await client.get(f"/v1/discord/guilds/{_GUILD}/channels")
    assert unavailable.status_code == 502
    assert unavailable.json() == {"detail": "Discord is unavailable."}
    _assert_token_absent(unavailable.text)
    assert "discord.com" not in unavailable.text


async def test_bot_channel_stores_discord_names_not_the_request(
    client: AsyncClient,
    discord_api: FakeDiscord,
) -> None:
    await _signup(client, email="discord-bot-channel@example.com")
    _url, query = await _connect(client)
    _allow(discord_api, _GUILD, "Old name")
    connected = await client.get(
        "/v1/discord/callback",
        params={"state": query["state"][0], "guild_id": _GUILD},
    )
    assert connected.status_code == 302
    discord_api.guilds[_GUILD] = DiscordHttpResult(200, {"name": "  Live server  "})
    discord_api.channels[_GUILD] = DiscordHttpResult(
        200,
        [
            {"id": _CHANNEL, "name": "  alerts  ", "type": 0, "position": 3},
            {"id": "333333333333333333", "name": "voice", "type": 2, "position": 0},
        ],
    )
    before_calls = len(discord_api.calls)
    created = await client.post(
        "/v1/channels",
        json={
            "name": "Ops discord",
            "type": "discord",
            "config": {
                "guild_id": _GUILD,
                "channel_id": _CHANNEL,
                "guild_name": "Posted name",
                "channel_name": "Posted channel",
            },
        },
    )
    assert created.status_code == 201
    assert created.json()["config"] == {
        "guild_id": _GUILD,
        "guild_name": "Live server",
        "channel_id": _CHANNEL,
        "channel_name": "alerts",
    }
    assert discord_api.calls[before_calls:] == [
        f"/guilds/{_GUILD}",
        f"/guilds/{_GUILD}/channels",
    ]
    channel_id = created.json()["id"]
    guilds = await client.get("/v1/discord/guilds")
    assert guilds.json()["guilds"] == [{"id": _GUILD, "name": "Live server"}]

    discord_api.channels[_GUILD] = DiscordHttpResult(
        200,
        [{"id": _CHANNEL, "name": "pages", "type": 5, "position": 0}],
    )
    discord_api.guilds[_GUILD] = DiscordHttpResult(200, {"name": "Renamed"})
    patched = await client.patch(
        f"/v1/channels/{channel_id}",
        json={
            "config": {
                "guild_id": _GUILD,
                "channel_id": _CHANNEL,
                "guild_name": "ignore",
                "channel_name": "ignore",
            }
        },
    )
    assert patched.status_code == 200
    assert patched.json()["config"]["guild_name"] == "Renamed"
    assert patched.json()["config"]["channel_name"] == "pages"

    before = await _count_channels()
    calls = len(discord_api.calls)
    not_installed = await client.post(
        "/v1/channels",
        json={
            "name": "Missing",
            "type": "discord",
            "config": {"guild_id": _GUILD_ALT, "channel_id": _CHANNEL},
        },
    )
    assert not_installed.status_code == 400
    assert not_installed.json() == {"detail": "Invalid channel config"}
    assert await _count_channels() == before
    assert len(discord_api.calls) == calls

    both = await client.post(
        "/v1/channels",
        json={
            "name": "Both",
            "type": "discord",
            "config": {
                "webhook_url": _DISCORD_URL,
                "guild_id": _GUILD,
                "channel_id": _CHANNEL,
            },
        },
    )
    assert both.status_code == 400
    assert both.json() == {"detail": "Invalid channel config"}
    assert await _count_channels() == before
    assert len(discord_api.calls) == calls
    _assert_token_absent(both.text)

    voice = await client.post(
        "/v1/channels",
        json={
            "name": "Voice",
            "type": "discord",
            "config": {"guild_id": _GUILD, "channel_id": "333333333333333333"},
        },
    )
    assert voice.status_code == 400
    assert await _count_channels() == before


async def test_bot_send_posts_cut_content_and_hides_the_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    long = _message(body="x" * 5000, description=_RUNBOOK)
    transport = _FakeTransport()
    channel = _channel(
        {
            "guild_id": _GUILD,
            "guild_name": "Live server",
            "channel_id": _CHANNEL,
            "channel_name": "alerts",
        }
    )
    with caplog.at_level(logging.DEBUG):
        await send(long, channel, transport)
    assert len(transport.requests) == 1
    request = transport.requests[0]
    assert request["method"] == "POST"
    assert request["url"] == f"https://discord.com/api/v10/channels/{_CHANNEL}/messages"
    full = f"Runbook: {_RUNBOOK}\n\nLast ping:\n{'x' * 5000}"
    assert request["json"]["content"] == "Down: Nightly backup"
    assert request["json"]["embeds"][0]["description"] == full[:4096]
    assert len(request["json"]["embeds"][0]["description"]) == 4096
    assert not request["json"]["embeds"][0]["description"].endswith("...")
    if request["headers"].get("Authorization") != f"Bot {_BOT_TOKEN}":
        raise AssertionError("bot send Authorization header was not the test token")
    _assert_token_absent(caplog.text)

    settings.discord_token = ""
    blocked = _FakeTransport()
    with pytest.raises(DeliveryError) as caught:
        await send(long, channel, blocked)
    assert str(caught.value) == "Discord is not configured"
    assert caught.value.retryable is False
    assert blocked.requests == []

    settings.discord_token = _BOT_TOKEN
    for status, retryable in ((429, True), (500, True), (403, False), (404, False)):
        failing = _FakeTransport(status)
        with pytest.raises(DeliveryError) as error:
            await send(_message(), channel, failing)
        assert error.value.retryable is retryable
        assert str(error.value) == f"HTTP {status}"


async def test_discord_http_client_does_not_log_the_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _Response:
        status_code = 302

        def json(self) -> object:
            raise ValueError("no body")

    class _Http:
        def __init__(self) -> None:
            self.headers: dict[str, str] | None = None
            self.url = ""

        async def __aenter__(self) -> _Http:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def get(self, url: str, headers: dict[str, str] | None = None) -> _Response:
            self.url = url
            self.headers = headers
            return _Response()

    http = _Http()
    with caplog.at_level(logging.DEBUG):
        result = await HttpxDiscordClient(lambda: http).get("/guilds/1", token=_BOT_TOKEN)
    assert result.status_code == 302
    assert result.body is None
    assert http.url == "https://discord.com/api/v10/guilds/1"
    assert http.headers is not None
    assert http.headers["User-Agent"] == _USER_AGENT
    if http.headers.get("Authorization") != f"Bot {_BOT_TOKEN}":
        raise AssertionError("Discord client did not send the test bot token")
    _assert_token_absent(caplog.text)

    class _Boom:
        async def __aenter__(self) -> _Boom:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def get(self, url: str, headers: dict[str, str] | None = None) -> object:
            raise RuntimeError(_BOT_TOKEN)

    with caplog.at_level(logging.DEBUG):
        failed = await HttpxDiscordClient(lambda: _Boom()).get("/guilds/1", token=_BOT_TOKEN)
    assert failed.status_code == 0
    assert failed.body is None
    _assert_token_absent(caplog.text)

    async with open_client() as opened:
        assert opened.follow_redirects is False
        assert opened.timeout.read == 10.0
