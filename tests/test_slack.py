"""Slack incoming webhooks and the connect flow. Fakes never dial slack.com."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator, Mapping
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
from alertify.db.models.slack import SlackInstall
from alertify.db.session import session_factory
from alertify.discord.state import sign_discord_state
from alertify.notifications import send
from alertify.notifications.message import AlertMessage
from alertify.slack.client import HttpxSlackClient, SlackHttpResult, open_client
from alertify.slack.state import read_slack_state, sign_slack_state
from services.api.deps import get_slack_client
from services.api.main import app
from tests.conftest import confirm_signup

UTC = timezone.utc
_PASSWORD = "correct-horse"
_OCCURRED = datetime(2026, 3, 13, 15, 4, tzinfo=UTC)
_MONITOR_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_WORKSPACE_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
_CLIENT_ID = "test-slack-client-id"
_CLIENT_SECRET = "test-slack-client-secret"
_SIGNING_SECRET = "test-slack-signing-secret"
_ACCESS_TOKEN = "xoxb-test-slack-access-token"
_WEBHOOK = "https://hooks.slack.com/services/T00/B00/test-slack-webhook"
_WEBHOOK_NEXT = "https://hooks.slack.com/services/T00/B00/test-slack-webhook-next"
_OTHER_SECRET = "another-test-secret-not-the-auth-one"
_CODE = "oauth-code-must-not-leak"
_REDIRECT = "http://localhost:8000/v1/slack/callback"
_ORIGIN = "http://localhost:3000"
_USER_AGENT = "Alerty (https://alerty.in, 1.0)"
_TOKEN_URL = "https://slack.com/api/oauth.v2.access"
_TEAM = "T0123456789"
_CHANNEL = "C0123456789"
_TEST_TEXT = "Alerty test alert."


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
            {"method": method, "url": url, "json": json, "headers": dict(headers or {})}
        )
        return type("Response", (), {"status_code": 200})()

    async def send_mail(self, **kwargs: Any) -> None:
        raise AssertionError("Slack does not send mail")


def _message() -> AlertMessage:
    return AlertMessage(
        monitor_name="Nightly backup",
        event_type="monitor.down",
        occurred_at=_OCCURRED,
        monitor_id=_MONITOR_ID,
        workspace_id=_WORKSPACE_ID,
    )


def _channel(config: dict[str, Any]) -> Channel:
    return Channel(
        workspace_id=_WORKSPACE_ID,
        name="Slack",
        type="slack",
        config=config,
        enabled=True,
    )


def _body(
    *,
    team_id: str = _TEAM,
    team_name: str = "  Alerty HQ  ",
    channel_id: str = _CHANNEL,
    channel: str = "  #alerts  ",
    url: str | None = _WEBHOOK,
    ok: bool = True,
    token: str = _ACCESS_TOKEN,
    include_webhook: bool = True,
) -> dict[str, Any]:
    hook: dict[str, Any] = {"channel": channel, "channel_id": channel_id}
    if include_webhook:
        hook["url"] = url
    return {
        "ok": ok,
        "access_token": token,
        "team": {"id": team_id, "name": team_name},
        "incoming_webhook": hook,
    }


@pytest.fixture(autouse=True)
def _slack_settings() -> Iterator[None]:
    """Use fake Slack credentials so a developer .env secret is never read or logged."""
    saved = (
        settings.slack_client_id,
        settings.slack_client_secret,
        settings.slack_signing_secret,
        settings.slack_redirect_uri,
        settings.frontend_origin,
    )
    settings.slack_client_id = _CLIENT_ID
    settings.slack_client_secret = _CLIENT_SECRET
    settings.slack_signing_secret = _SIGNING_SECRET
    settings.slack_redirect_uri = _REDIRECT
    settings.frontend_origin = _ORIGIN
    yield
    (
        settings.slack_client_id,
        settings.slack_client_secret,
        settings.slack_signing_secret,
        settings.slack_redirect_uri,
        settings.frontend_origin,
    ) = saved


@pytest.fixture
def slack_api() -> Iterator[FakeSlack]:
    fake = FakeSlack()
    app.dependency_overrides[get_slack_client] = lambda: fake
    yield fake


class FakeSlack:
    """Records the token-exchange form. It does not keep a copy in a log."""

    def __init__(self) -> None:
        self.forms: list[dict[str, str]] = []
        self.result = SlackHttpResult(200, _body())

    async def exchange(self, form: Mapping[str, str]) -> SlackHttpResult:
        self.forms.append(dict(form))
        return self.result


def _assert_secrets_absent(text: str) -> None:
    leaked = (
        (_CLIENT_SECRET, "client secret"),
        (_SIGNING_SECRET, "signing secret"),
        (_ACCESS_TOKEN, "access token"),
        (_WEBHOOK, "webhook URL"),
        (_WEBHOOK_NEXT, "webhook URL"),
    )
    for secret, label in leaked:
        if secret in text:
            raise AssertionError(f"{label} appeared in logs or a redirect")


def _assert_exchange(form: Mapping[str, str], code: str) -> None:
    assert list(form) == ["client_id", "client_secret", "code", "redirect_uri"]
    assert form["client_id"] == _CLIENT_ID
    assert form["code"] == code
    assert form["redirect_uri"] == _REDIRECT
    if form["client_secret"] != _CLIENT_SECRET:
        raise AssertionError("token exchange did not send the Slack client secret")
    if _SIGNING_SECRET in form.values() or _ACCESS_TOKEN in form.values():
        raise AssertionError("a Slack secret was included in the token exchange")


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


async def _signup(client: AsyncClient, *, email: str) -> None:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    await confirm_signup(client, email)


async def _connect(client: AsyncClient) -> tuple[str, dict[str, list[str]]]:
    response = await client.get("/v1/slack/connect")
    assert response.status_code == 200
    url = response.json()["url"]
    parts = urlsplit(url)
    assert parts.scheme == "https"
    assert parts.netloc == "slack.com"
    assert parts.path == "/oauth/v2/authorize"
    return url, _query(url)


async def _install_count() -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(SlackInstall)) or 0)


async def _channel_count() -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(Channel)) or 0)


async def test_connect_url_query_and_state_expiry(client: AsyncClient, slack_api: FakeSlack) -> None:
    await _signup(client, email="slack-connect@example.com")
    url, query = await _connect(client)
    parts = urlsplit(url)
    assert [pair.split("=", 1)[0] for pair in parts.query.split("&")] == [
        "client_id",
        "scope",
        "redirect_uri",
        "state",
    ]
    assert set(query) == {"client_id", "scope", "redirect_uri", "state"}
    assert query["client_id"] == [_CLIENT_ID]
    assert query["scope"] == ["incoming-webhook"]
    assert query["redirect_uri"] == [_REDIRECT]
    assert slack_api.forms == []
    if _CLIENT_SECRET in url or _SIGNING_SECRET in url:
        raise AssertionError("Slack secret appeared in the authorize URL")

    state = query["state"][0]
    issued = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    signed = sign_slack_state(
        workspace_id=_WORKSPACE_ID,
        user_id=_MONITOR_ID,
        secret=settings.auth_secret,
        now=issued,
    )
    assert read_slack_state(signed, secret=settings.auth_secret, now=issued + timedelta(minutes=9))
    assert (
        read_slack_state(signed, secret=settings.auth_secret, now=issued + timedelta(minutes=11))
        is None
    )
    assert read_slack_state(signed, secret=_OTHER_SECRET, now=issued) is None
    assert read_slack_state(state, secret=_OTHER_SECRET) is None
    foreign = sign_discord_state(
        workspace_id=_WORKSPACE_ID,
        user_id=_MONITOR_ID,
        secret=settings.auth_secret,
        now=issued,
    )
    assert read_slack_state(foreign, secret=settings.auth_secret, now=issued) is None
    me = await client.get("/v1/auth/me")
    claims = read_slack_state(state, secret=settings.auth_secret)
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
    assert read_slack_state(session_token, secret=settings.auth_secret) is None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as bare:
        bare.cookies.set(settings.auth_cookie_name, state)
        rejected = await bare.get("/v1/slack/installs")
        anon = await bare.get("/v1/slack/connect")
    assert rejected.status_code == 401
    assert anon.status_code == 401


async def test_connect_requires_client_id_and_secret(
    client: AsyncClient,
    slack_api: FakeSlack,
) -> None:
    await _signup(client, email="slack-unconfigured@example.com")
    settings.slack_client_secret = ""
    missing_secret = await client.get("/v1/slack/connect")
    assert missing_secret.status_code == 400
    assert missing_secret.json() == {"detail": "Slack is not configured"}

    settings.slack_client_secret = _CLIENT_SECRET
    settings.slack_client_id = "   "
    missing_id = await client.get("/v1/slack/connect")
    assert missing_id.status_code == 400
    assert missing_id.json() == {"detail": "Slack is not configured"}

    settings.slack_client_id = _CLIENT_ID
    settings.slack_client_secret = "   "
    blank_secret = await client.get("/v1/slack/connect")
    assert blank_secret.status_code == 400
    assert slack_api.forms == []

    settings.slack_client_secret = _CLIENT_SECRET
    ready = await client.get("/v1/slack/connect")
    assert ready.status_code == 200
    assert _query(ready.json()["url"])["client_id"] == [_CLIENT_ID]


async def test_callback_denied_bad_state_and_slack_errors(
    client: AsyncClient,
    slack_api: FakeSlack,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _signup(client, email="slack-callback-error@example.com")
    settings.frontend_origin = "http://localhost:3000/"
    _url, query = await _connect(client)
    state = query["state"][0]
    me = (await client.get("/v1/auth/me")).json()
    workspace_id = uuid.UUID(me["workspace"]["id"])
    user_id = uuid.UUID(me["user"]["id"])

    with caplog.at_level(logging.DEBUG):
        denied = await client.get(
            "/v1/slack/callback",
            params={
                "error": "access_denied",
                "state": state,
                "code": _CODE,
                "redirect": "https://evil.example",
            },
        )
        assert denied.status_code == 302
        assert denied.headers["location"] == f"{_ORIGIN}/channels?slack=denied"
        assert "evil.example" not in denied.headers["location"]
        assert _CODE not in denied.headers["location"]

        other = await client.get(
            "/v1/slack/callback",
            params={"error": "invalid_scope", "code": _CODE},
        )
        assert other.status_code == 302
        assert other.headers["location"] == f"{_ORIGIN}/channels?slack=error"
        assert slack_api.forms == []

        bad = await client.get(
            "/v1/slack/callback",
            params={"state": "not-a-state", "code": _CODE},
        )
        assert bad.headers["location"].endswith("/channels?slack=error")
        assert _CODE not in bad.headers["location"]

        expired = sign_slack_state(
            workspace_id=workspace_id,
            user_id=user_id,
            secret=settings.auth_secret,
            now=datetime.now(UTC) - timedelta(minutes=11),
        )
        expired_response = await client.get(
            "/v1/slack/callback",
            params={"state": expired, "code": _CODE},
        )
        assert expired_response.headers["location"].endswith("/channels?slack=error")

        other_secret = sign_slack_state(
            workspace_id=workspace_id,
            user_id=user_id,
            secret=_OTHER_SECRET,
        )
        foreign = await client.get(
            "/v1/slack/callback",
            params={"state": other_secret, "code": _CODE},
        )
        assert foreign.headers["location"].endswith("/channels?slack=error")

        mismatched_workspace = sign_slack_state(
            workspace_id=uuid.uuid4(),
            user_id=user_id,
            secret=settings.auth_secret,
        )
        mismatch = await client.get(
            "/v1/slack/callback",
            params={"state": mismatched_workspace, "code": _CODE},
        )
        assert mismatch.headers["location"].endswith("/channels?slack=error")

        mismatched_user = sign_slack_state(
            workspace_id=workspace_id,
            user_id=uuid.uuid4(),
            secret=settings.auth_secret,
        )
        user_mismatch = await client.get(
            "/v1/slack/callback",
            params={"state": mismatched_user, "code": _CODE},
        )
        assert user_mismatch.headers["location"].endswith("/channels?slack=error")

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as bare:
            missing = await bare.get(
                "/v1/slack/callback",
                params={"state": state, "code": _CODE},
            )
        assert missing.status_code == 302
        assert missing.status_code != 401
        assert missing.headers["location"].endswith("/channels?slack=error")
        assert "Not authenticated" not in missing.text

        _url, query = await _connect(client)
        state = query["state"][0]
        blank_code = await client.get("/v1/slack/callback", params={"state": state, "code": "   "})
        assert blank_code.headers["location"].endswith("/channels?slack=error")
        assert slack_api.forms == []

        slack_api.result = SlackHttpResult(
            200,
            _body(ok=False, url=_WEBHOOK),
        )
        _url, query = await _connect(client)
        state = query["state"][0]
        failed = await client.get("/v1/slack/callback", params={"state": state, "code": _CODE})
        assert failed.headers["location"].endswith("/channels?slack=error")

        slack_api.result = SlackHttpResult(200, _body(include_webhook=False))
        _url, query = await _connect(client)
        state = query["state"][0]
        missing_url = await client.get(
            "/v1/slack/callback",
            params={"state": state, "code": _CODE},
        )
        assert missing_url.headers["location"].endswith("/channels?slack=error")

        slack_api.result = SlackHttpResult(
            200,
            _body(url="http://hooks.slack.com/services/T00/B00/plain"),
        )
        _url, query = await _connect(client)
        state = query["state"][0]
        insecure = await client.get("/v1/slack/callback", params={"state": state, "code": _CODE})
        assert insecure.headers["location"].endswith("/channels?slack=error")

        slack_api.result = SlackHttpResult(200, _body(team_id="T" + ("1" * 32)))
        _url, query = await _connect(client)
        state = query["state"][0]
        long_id = await client.get("/v1/slack/callback", params={"state": state, "code": _CODE})
        assert long_id.headers["location"].endswith("/channels?slack=error")

        slack_api.result = SlackHttpResult(200, _body(channel="##alerts"))
        _url, query = await _connect(client)
        state = query["state"][0]
        hashed = await client.get("/v1/slack/callback", params={"state": state, "code": _CODE})
        assert hashed.headers["location"].endswith("/channels?slack=error")

        slack_api.result = SlackHttpResult(200, _body(team_name="N" * 256))
        _url, query = await _connect(client)
        state = query["state"][0]
        long_name = await client.get("/v1/slack/callback", params={"state": state, "code": _CODE})
        assert long_name.headers["location"].endswith("/channels?slack=error")

    assert len(slack_api.forms) == 6
    assert await _install_count() == 0
    _assert_secrets_absent(caplog.text)
    our_logs = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith(("alertify", "services"))
    )
    if _CODE in our_logs:
        raise AssertionError("oauth code appeared in application logs")


async def test_callback_success_upserts_and_hides_secrets(
    client: AsyncClient,
    slack_api: FakeSlack,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _signup(client, email="slack-callback-ok@example.com")
    settings.frontend_origin = "http://localhost:3000/"
    _url, query = await _connect(client)
    state = query["state"][0]
    slack_api.result = SlackHttpResult(200, _body())

    with caplog.at_level(logging.DEBUG):
        connected = await client.get(
            "/v1/slack/callback",
            params={"state": state, "code": _CODE, "redirect": "https://evil.example"},
        )
    assert connected.status_code == 302
    location = connected.headers["location"]
    assert "evil.example" not in location
    assert _CODE not in location
    assert state not in location
    _assert_secrets_absent(location)
    parsed = _query(location)
    assert parsed["slack"] == ["connected"]
    install_id = uuid.UUID(parsed["install"][0])
    assert location == f"{_ORIGIN}/channels?slack=connected&install={install_id}"
    assert len(slack_api.forms) == 1
    _assert_exchange(slack_api.forms[0], _CODE)
    _assert_secrets_absent(caplog.text)
    our_logs = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith(("alertify", "services"))
    )
    if _CODE in our_logs or state in our_logs:
        raise AssertionError("oauth code or state appeared in application logs")

    async with session_factory() as session:
        row = await session.get(SlackInstall, install_id)
        assert row is not None
        assert row.team_id == _TEAM
        assert row.team_name == "Alerty HQ"
        assert row.channel_id == _CHANNEL
        assert row.channel_name == "alerts"
        if row.webhook_url != _WEBHOOK:
            raise AssertionError("install did not store the Slack webhook")
        assert "access_token" not in SlackInstall.__table__.columns
        past = datetime(2020, 1, 1, tzinfo=UTC)
        row.updated_at = past
        await session.commit()
        workspace_id = row.workspace_id

    slack_api.result = SlackHttpResult(
        200,
        _body(team_name="  Renamed team  ", channel="  #pages  ", url=_WEBHOOK_NEXT),
    )
    replay = await client.get("/v1/slack/callback", params={"state": state, "code": _CODE})
    assert replay.headers["location"].endswith("/channels?slack=error")
    _url, query = await _connect(client)
    again = await client.get(
        "/v1/slack/callback",
        params={"state": query["state"][0], "code": _CODE},
    )
    assert again.status_code == 302
    assert _query(again.headers["location"])["install"] == [str(install_id)]
    _assert_secrets_absent(again.headers["location"])
    assert await _install_count() == 1
    async with session_factory() as session:
        row = await session.get(SlackInstall, install_id)
        assert row is not None
        assert row.team_name == "Renamed team"
        assert row.channel_name == "pages"
        if row.webhook_url != _WEBHOOK_NEXT:
            raise AssertionError("install did not update the Slack webhook")
        assert row.updated_at > past
        assert row.workspace_id == workspace_id


async def test_installs_list_orders_names_and_hides_the_webhook(
    client: AsyncClient,
    slack_api: FakeSlack,
) -> None:
    await _signup(client, email="slack-list@example.com")
    _url, query = await _connect(client)
    state = query["state"][0]
    installs = (
        ("TALPHA", "Alpha", "C9", "alerts", _WEBHOOK),
        ("TBETA", "Beta", "C3", "zed", _WEBHOOK_NEXT),
        ("TALPHA", "Alpha", "C2", "zed", _WEBHOOK),
        ("TALPHA", "Alpha", "C1", "alerts", _WEBHOOK_NEXT),
    )
    for team_id, team_name, channel_id, channel_name, url in installs:
        slack_api.result = SlackHttpResult(
            200,
            _body(
                team_id=team_id,
                team_name=team_name,
                channel_id=channel_id,
                channel=channel_name,
                url=url,
            ),
        )
        _url, fresh = await _connect(client)
        response = await client.get(
            "/v1/slack/callback",
            params={"state": fresh["state"][0], "code": _CODE},
        )
        assert response.status_code == 302

    listed = await client.get("/v1/slack/installs")
    assert listed.status_code == 200
    rows = listed.json()["installs"]
    assert [set(row) for row in rows] == [
        {"id", "team_id", "team_name", "channel_id", "channel_name"}
    ] * 4
    assert [(row["team_name"], row["channel_name"]) for row in rows] == [
        ("Alpha", "alerts"),
        ("Alpha", "alerts"),
        ("Alpha", "zed"),
        ("Beta", "zed"),
    ]
    assert rows == sorted(rows, key=lambda row: (row["team_name"], row["channel_name"], row["id"]))
    _assert_secrets_absent(listed.text)
    assert "webhook_url" not in listed.text
    assert "hooks.slack.com" not in listed.text

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as other:
        await _signup(other, email="slack-other@example.com")
        hidden = await other.get("/v1/slack/installs")
        assert hidden.status_code == 200
        assert hidden.json() == {"installs": []}
        before = await _channel_count()
        stolen = await other.post(
            "/v1/channels",
            json={
                "name": "Stolen",
                "type": "slack",
                "config": {"install_id": rows[0]["id"]},
            },
        )
        assert stolen.status_code == 400
        assert stolen.json() == {"detail": "Invalid channel config"}
        assert await _channel_count() == before


async def test_channel_config_from_install_or_legacy_webhook(
    client: AsyncClient,
    slack_api: FakeSlack,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _signup(client, email="slack-channel@example.com")
    _url, query = await _connect(client)
    state = query["state"][0]
    slack_api.result = SlackHttpResult(200, _body())
    connected = await client.get("/v1/slack/callback", params={"state": state, "code": _CODE})
    install_id = _query(connected.headers["location"])["install"][0]
    slack_api.result = SlackHttpResult(
        200,
        _body(
            channel_id="C999",
            channel="  #pages  ",
            team_name="  Renamed team  ",
            url=_WEBHOOK_NEXT,
        ),
    )
    replay = await client.get("/v1/slack/callback", params={"state": state, "code": _CODE})
    assert replay.headers["location"].endswith("/channels?slack=error")
    _url, query = await _connect(client)
    second = await client.get(
        "/v1/slack/callback",
        params={"state": query["state"][0], "code": _CODE},
    )
    second_id = _query(second.headers["location"])["install"][0]
    assert second_id != install_id

    with caplog.at_level(logging.DEBUG):
        created = await client.post(
            "/v1/channels",
            json={
                "name": "Ops slack",
                "type": "slack",
                "config": {
                    "install_id": install_id,
                    "team_id": "TPOSTED",
                    "team_name": "Posted team",
                    "channel_id": "CPOSTED",
                    "channel_name": "Posted channel",
                    "webhook_url": "",
                },
            },
        )
    assert created.status_code == 201
    expected = {
        "webhook_url": _WEBHOOK,
        "team_id": _TEAM,
        "team_name": "Alerty HQ",
        "channel_id": _CHANNEL,
        "channel_name": "alerts",
    }
    assert created.json()["config"] == expected
    channel_id = created.json()["id"]
    async with session_factory() as session:
        stored = await session.get(Channel, uuid.UUID(channel_id))
        assert stored is not None
        assert dict(stored.config) == expected
    _assert_secrets_absent(caplog.text)

    patched = await client.patch(
        f"/v1/channels/{channel_id}",
        json={
            "config": {
                "install_id": second_id,
                "team_name": "ignore",
                "channel_name": "ignore",
                "webhook_url": "   ",
            }
        },
    )
    assert patched.status_code == 200
    assert patched.json()["config"] == {
        "webhook_url": _WEBHOOK_NEXT,
        "team_id": _TEAM,
        "team_name": "Renamed team",
        "channel_id": "C999",
        "channel_name": "pages",
    }

    before = await _channel_count()
    unknown = await client.post(
        "/v1/channels",
        json={
            "name": "Missing",
            "type": "slack",
            "config": {"install_id": str(uuid.uuid4())},
        },
    )
    assert unknown.status_code == 400
    assert unknown.json() == {"detail": "Invalid channel config"}
    assert await _channel_count() == before

    both = await client.post(
        "/v1/channels",
        json={
            "name": "Both",
            "type": "slack",
            "config": {"install_id": install_id, "webhook_url": _WEBHOOK},
        },
    )
    assert both.status_code == 400
    assert both.json() == {"detail": "Invalid channel config"}
    assert await _channel_count() == before
    unchanged = await client.get("/v1/channels")
    current = next(row for row in unchanged.json() if row["id"] == channel_id)
    assert current["config"]["channel_name"] == "pages"

    both_patch = await client.patch(
        f"/v1/channels/{channel_id}",
        json={"config": {"install_id": install_id, "webhook_url": _WEBHOOK}},
    )
    assert both_patch.status_code == 400
    again = await client.get("/v1/channels")
    current = next(row for row in again.json() if row["id"] == channel_id)
    assert current["config"]["webhook_url"] == _WEBHOOK_NEXT
    assert current["config"]["channel_name"] == "pages"

    legacy = await client.post(
        "/v1/channels",
        json={
            "name": "Legacy slack",
            "type": "slack",
            "config": {
                "webhook_url": f"  {_WEBHOOK}  ",
                "team_name": "Posted",
                "install_id": "   ",
                "note": "drop me",
            },
        },
    )
    assert legacy.status_code == 201
    assert legacy.json()["config"] == {"webhook_url": _WEBHOOK}
    legacy_id = legacy.json()["id"]
    edited = await client.patch(
        f"/v1/channels/{legacy_id}",
        json={"config": {"webhook_url": f"  {_WEBHOOK_NEXT}  ", "team_id": "TPOSTED"}},
    )
    assert edited.status_code == 200
    assert edited.json()["config"] == {"webhook_url": _WEBHOOK_NEXT}


async def test_send_posts_text_and_the_test_sentence_hides_the_webhook(
    caplog: pytest.LogCaptureFixture,
) -> None:
    message = _message()
    transport = _FakeTransport()
    connected = _channel(
        {
            "webhook_url": _WEBHOOK,
            "team_id": _TEAM,
            "team_name": "Alerty HQ",
            "channel_id": _CHANNEL,
            "channel_name": "alerts",
        }
    )
    with caplog.at_level(logging.DEBUG):
        await send(message, connected, transport)
        await deliver_test_alert(_channel({"webhook_url": _WEBHOOK}), transport)
    assert transport.requests[0]["method"] == "POST"
    assert transport.requests[0]["url"] == _WEBHOOK
    assert transport.requests[0]["json"] == {
        "text": "Down: Nightly backup",
        "attachments": [
            {
                "color": "#C0392B",
                "blocks": [
                    {
                        "type": "header",
                        "text": {"type": "plain_text", "text": "Down: Nightly backup"},
                    },
                    {
                        "type": "section",
                        "fields": [
                            {
                                "type": "mrkdwn",
                                "text": "*Time:*\n2026-03-13 15:04:00 UTC",
                            }
                        ],
                    },
                ],
            }
        ],
    }
    assert transport.requests[1]["json"] == {"text": _TEST_TEXT}
    _assert_secrets_absent(caplog.text)


async def test_http_client_does_not_log_secrets(caplog: pytest.LogCaptureFixture) -> None:
    class _Response:
        status_code = 200

        def json(self) -> object:
            return {
                "ok": True,
                "access_token": _ACCESS_TOKEN,
                "incoming_webhook": {"url": _WEBHOOK},
            }

    class _Http:
        def __init__(self) -> None:
            self.url = ""
            self.data: dict[str, str] | None = None
            self.headers: dict[str, str] | None = None

        async def __aenter__(self) -> _Http:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def post(
            self,
            url: str,
            data: dict[str, str] | None = None,
            headers: dict[str, str] | None = None,
        ) -> _Response:
            self.url = url
            self.data = data
            self.headers = headers
            return _Response()

    http = _Http()
    form = {
        "client_id": _CLIENT_ID,
        "client_secret": _CLIENT_SECRET,
        "code": _CODE,
        "redirect_uri": _REDIRECT,
        "signing_secret": _SIGNING_SECRET,
    }
    with caplog.at_level(logging.DEBUG):
        result = await HttpxSlackClient(lambda: http).exchange(form)
    assert result.status_code == 200
    assert isinstance(result.body, dict)
    if result.body.get("access_token") != _ACCESS_TOKEN:
        raise AssertionError("Slack client did not return the token body")
    assert http.url == _TOKEN_URL
    assert http.headers is not None
    assert http.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert http.headers["User-Agent"] == _USER_AGENT
    assert http.data is not None
    _assert_exchange(http.data, _CODE)
    if _SIGNING_SECRET in http.data.values() or _WEBHOOK in "".join(http.data.values()):
        raise AssertionError("Slack client forwarded a secret it should have dropped")
    _assert_secrets_absent(caplog.text)

    class _Redirect:
        status_code = 302

        def json(self) -> object:
            raise ValueError("no body")

    class _RedirectHttp(_Http):
        async def post(
            self,
            url: str,
            data: dict[str, str] | None = None,
            headers: dict[str, str] | None = None,
        ) -> _Redirect:
            return _Redirect()

    with caplog.at_level(logging.DEBUG):
        redirected = await HttpxSlackClient(lambda: _RedirectHttp()).exchange(form)
    assert redirected.status_code == 302
    assert redirected.body is None

    class _Boom:
        async def __aenter__(self) -> _Boom:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def post(
            self,
            url: str,
            data: dict[str, str] | None = None,
            headers: dict[str, str] | None = None,
        ) -> object:
            raise RuntimeError(_CLIENT_SECRET)

    with caplog.at_level(logging.DEBUG):
        failed = await HttpxSlackClient(lambda: _Boom()).exchange(form)
    assert failed.status_code == 0
    assert failed.body is None
    _assert_secrets_absent(caplog.text)

    async with open_client() as opened:
        assert opened.follow_redirects is False
        assert opened.timeout.read == 10.0


def test_settings_repr_hides_slack_secrets() -> None:
    text = repr(settings)
    if _CLIENT_SECRET in text or _SIGNING_SECRET in text:
        raise AssertionError("Slack secret appeared in settings repr")
