"""Email verification, password reset, Google takeover, and route budgets."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from starlette.requests import Request

from alertify.auth.errors import InvalidToken
from alertify.auth.google import GoogleClaims
from alertify.auth.passwords import hash_password, password_matches
from alertify.auth.tokens import (
    issue_email_verify_token,
    issue_password_reset_token,
    issue_token,
    read_password_reset_token,
    read_session,
)
from alertify.config import settings
from alertify.db.models.identity import PasswordResetNonce, User, WorkspaceMember
from alertify.db.session import session_factory
from alertify.discord.state import read_discord_state, sign_discord_state
from alertify.http.client_ip import client_ip
from alertify.http.docs import docs_kwargs
from alertify.pings.rate_limit import PingRateLimiter
from alertify.slack.state import read_slack_state, sign_slack_state
from alertify.telegram.token import read_connect_token, sign_connect_token
from services.api.access_log import MonitorAccessFilter
from services.api.deps import get_google_verifier
from services.api.main import app
from tests.conftest import _open_client, confirm_signup

_PASSWORD = "correct-horse"
_NEXT_PASSWORD = "correct-horse-2"


def _claims(credential: str, identities: dict[str, GoogleClaims]) -> GoogleClaims:
    try:
        return identities[credential]
    except KeyError as exc:
        from alertify.auth.errors import GoogleTokenError

        raise GoogleTokenError("bad token") from exc


@pytest.fixture
def google_identities() -> dict[str, GoogleClaims]:
    identities: dict[str, GoogleClaims] = {}

    def verify(credential: str, client_id: str) -> GoogleClaims:
        assert client_id == settings.google_client_id
        return _claims(credential, identities)

    app.dependency_overrides[get_google_verifier] = lambda: verify
    return identities


async def _user(email: str) -> User:
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.email == email))
        assert user is not None
        return user


async def _begin_signup(client: AsyncClient, email: str = "ada@example.com") -> None:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    assert response.json() == {"email": email.strip().lower()}
    assert "set-cookie" not in response.headers


async def _signup(client: AsyncClient, email: str = "ada@example.com") -> dict[str, object]:
    await _begin_signup(client, email)
    return await confirm_signup(client, email)


def _enable_smtp(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    sent: list[dict[str, object]] = []

    async def capture(**kwargs: object) -> None:
        sent.append(kwargs)

    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_from", "alerts@example.com")
    monkeypatch.setattr("alertify.auth.mail.default_transport.send_mail", capture)
    return sent


def test_client_ip_prefers_one_real_address_and_ignores_forwarded() -> None:
    request = Request(
        {
            "type": "http",
            "headers": [
                (b"x-forwarded-for", b"198.51.100.4"),
                (b"x-real-ip", b"203.0.113.9"),
            ],
            "client": ("127.0.0.1", 9),
        }
    )
    assert client_ip(request) == "203.0.113.9"
    listed = Request(
        {
            "type": "http",
            "headers": [(b"x-real-ip", b"203.0.113.9, 198.51.100.4")],
            "client": ("127.0.0.1", 9),
        }
    )
    assert client_ip(listed) == "127.0.0.1"
    missing = Request({"type": "http", "headers": [], "client": None})
    assert client_ip(missing) == "unknown"


def test_docs_stay_on_in_development_only() -> None:
    assert docs_kwargs("development") == {}
    assert docs_kwargs("production") == {
        "docs_url": None,
        "redoc_url": None,
        "openapi_url": None,
    }
    assert app.docs_url == "/docs"


def test_access_log_hides_the_monitor_segment() -> None:
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1", "GET", "/v1/monitors/secret-token/pings?limit=1", "1.1", 200),
        exc_info=None,
    )
    assert MonitorAccessFilter().filter(record) is True
    assert isinstance(record.args, tuple)
    assert record.args[2] == "/v1/monitors/:id/pings?limit=1"
    assert "secret-token" not in record.args[2]


def test_connect_nonces_are_single_use() -> None:
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    user_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    slack = sign_slack_state(
        workspace_id=workspace_id,
        user_id=user_id,
        secret=settings.auth_secret,
        now=now,
    )
    assert read_slack_state(slack, secret=settings.auth_secret, now=now) is not None
    assert read_slack_state(slack, secret=settings.auth_secret, now=now) is None
    discord = sign_discord_state(
        workspace_id=workspace_id,
        user_id=user_id,
        secret=settings.auth_secret,
        now=now,
    )
    assert read_discord_state(discord, secret=settings.auth_secret, now=now) is not None
    assert read_discord_state(discord, secret=settings.auth_secret, now=now) is None
    telegram = sign_connect_token(
        chat_id="1",
        chat_type="private",
        chat_title="Ada",
        message_thread_id=None,
        secret=settings.auth_secret,
        now=now,
    )
    assert read_connect_token(telegram, secret=settings.auth_secret, now=now) is not None
    assert read_connect_token(telegram, secret=settings.auth_secret, now=now) is None


def test_reset_token_read_does_not_spend_the_nonce() -> None:
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    user_id = uuid.uuid4()
    token = issue_password_reset_token(user_id=user_id, secret=settings.auth_secret, now=now)
    first = read_password_reset_token(token, secret=settings.auth_secret, now=now)
    second = read_password_reset_token(token, secret=settings.auth_secret, now=now)
    assert first is not None
    assert second is not None
    assert first.user_id == user_id
    assert second == first
    still_valid = read_password_reset_token(
        token,
        secret=settings.auth_secret,
        now=now + timedelta(minutes=14),
    )
    assert still_valid is not None
    expired = read_password_reset_token(
        token,
        secret=settings.auth_secret,
        now=now + timedelta(minutes=15),
    )
    assert expired is None


def test_an_account_token_is_not_a_session() -> None:
    token = issue_email_verify_token(user_id=uuid.uuid4(), secret=settings.auth_secret)
    with pytest.raises(InvalidToken):
        read_session(token, secret=settings.auth_secret)


async def test_verify_sets_the_timestamp_and_does_not_set_a_cookie(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _enable_smtp(monkeypatch)
    await _begin_signup(client)
    assert len(sent) == 1
    assert sent[0]["recipient"] == "ada@example.com"
    assert sent[0]["subject"] == "Your Alerty code"
    body = str(sent[0]["body"])
    html = str(sent[0]["html"])
    assert "123456" in body
    assert "123456" in html
    assert "15 minutes" in body
    assert "15 minutes" in html
    assert "verify?token=" not in body
    assert "<img" not in html.lower()
    user = await _user("ada@example.com")
    token = issue_email_verify_token(user_id=user.id, secret=settings.auth_secret)

    async with _open_client() as anonymous:
        verified = await anonymous.post("/v1/auth/verify", json={"token": token})
    assert verified.status_code == 204
    assert verified.content == b""
    assert "set-cookie" not in verified.headers
    user = await _user("ada@example.com")
    assert user.email_verified_at is not None
    verified_at = user.email_verified_at

    async with _open_client() as anonymous:
        again = await anonymous.post("/v1/auth/verify", json={"token": token})
    assert again.status_code == 204
    user = await _user("ada@example.com")
    assert user.email_verified_at == verified_at

    async with _open_client() as anonymous:
        rejected = await anonymous.post("/v1/auth/verify", json={"token": "not-a-token"})
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "This link is invalid or has expired"}


async def test_signup_still_succeeds_when_smtp_is_down(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(**kwargs: object) -> None:
        raise RuntimeError("smtp down")

    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_from", "alerts@example.com")
    monkeypatch.setattr("alertify.auth.mail.default_transport.send_mail", boom)
    await _begin_signup(client, "down@example.com")
    user = await _user("down@example.com")
    assert user.email_verified_at is None
    assert user.email_otp_hash is not None


async def test_forgot_is_always_204_and_reset_revokes_the_old_cookie(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _enable_smtp(monkeypatch)
    await _signup(client)
    sent.clear()
    old_cookie = client.cookies.get(settings.auth_cookie_name)
    assert isinstance(old_cookie, str)

    async with _open_client() as anonymous:
        unknown = await anonymous.post("/v1/auth/forgot", json={"email": "missing@example.com"})
    assert unknown.status_code == 204
    assert unknown.content == b""
    assert sent == []

    async with _open_client() as anonymous:
        forgot = await anonymous.post("/v1/auth/forgot", json={"email": " Ada@Example.com "})
    assert forgot.status_code == 204
    assert len(sent) == 1
    assert sent[0]["recipient"] == "ada@example.com"
    body = str(sent[0]["body"])
    marker = "http://localhost:3000/reset?token="
    assert marker in body
    assert "15 minutes" in body
    assert "1 hour" not in body
    html = str(sent[0]["html"])
    assert "15 minutes" in html
    assert "1 hour" not in html
    token = body.split(marker, 1)[1].strip()

    async with _open_client() as anonymous:
        rejected = await anonymous.post(
            "/v1/auth/reset",
            json={"token": "nope", "password": _NEXT_PASSWORD},
        )
        assert rejected.status_code == 400
        assert rejected.json() == {"detail": "This link is invalid or has expired"}
        missing_user = issue_password_reset_token(
            user_id=uuid.uuid4(),
            secret=settings.auth_secret,
        )
        wrong_purpose = await anonymous.post(
            "/v1/auth/reset",
            json={"token": missing_user, "password": _NEXT_PASSWORD},
        )
        assert wrong_purpose.status_code == 400
        reset = await anonymous.post(
            "/v1/auth/reset",
            json={"token": token, "password": _NEXT_PASSWORD},
        )
    assert reset.status_code == 200
    assert reset.json()["user"]["email"] == "ada@example.com"
    assert settings.auth_cookie_name in reset.cookies

    user = await _user("ada@example.com")
    assert user.session_version == 1
    assert password_matches(_NEXT_PASSWORD, user.password_hash)

    async with _open_client() as old:
        old.cookies.set(settings.auth_cookie_name, old_cookie)
        stale = await old.get("/v1/auth/me")
    assert stale.status_code == 401
    assert stale.json() == {"detail": "Not authenticated"}

    async with _open_client() as logging_in:
        success = await logging_in.post(
            "/v1/auth/login",
            json={"email": "ada@example.com", "password": _NEXT_PASSWORD},
        )
    assert success.status_code == 200

    async with _open_client() as anonymous:
        reused = await anonymous.post(
            "/v1/auth/reset",
            json={"token": token, "password": _NEXT_PASSWORD},
        )
    assert reused.status_code == 400
    assert reused.json() == {"detail": "This link is invalid or has expired"}
    async with session_factory() as session:
        spent = await session.scalar(select(func.count()).select_from(PasswordResetNonce))
    assert spent == 1


async def test_a_failed_reset_leaves_the_link_usable(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _enable_smtp(monkeypatch)
    await _begin_signup(client, "retry-reset@example.com")
    pending_user = await _user("retry-reset@example.com")
    assert pending_user.email_verified_at is None
    sent.clear()
    async with _open_client() as anonymous:
        forgot = await anonymous.post(
            "/v1/auth/forgot",
            json={"email": "retry-reset@example.com"},
        )
    assert forgot.status_code == 204
    body = str(sent[0]["body"])
    marker = "http://localhost:3000/reset?token="
    token = body.split(marker, 1)[1].strip()

    def boom(password: str) -> str:
        raise RuntimeError("hash failed")

    monkeypatch.setattr("alertify.auth.service.hash_password", boom)
    with pytest.raises(RuntimeError, match="hash failed"):
        async with _open_client() as anonymous:
            await anonymous.post(
                "/v1/auth/reset",
                json={"token": token, "password": _NEXT_PASSWORD},
            )
    monkeypatch.setattr("alertify.auth.service.hash_password", hash_password)

    user = await _user("retry-reset@example.com")
    assert user.session_version == 0
    assert user.email_verified_at is None
    assert password_matches(_PASSWORD, user.password_hash)
    async with session_factory() as session:
        pending = await session.scalar(select(func.count()).select_from(PasswordResetNonce))
    assert pending == 0

    async with _open_client() as anonymous:
        reset = await anonymous.post(
            "/v1/auth/reset",
            json={"token": token, "password": _NEXT_PASSWORD},
        )
    assert reset.status_code == 200
    user = await _user("retry-reset@example.com")
    assert user.session_version == 1
    assert user.email_verified_at is not None
    assert password_matches(_NEXT_PASSWORD, user.password_hash)
    async with session_factory() as session:
        spent = await session.scalar(select(func.count()).select_from(PasswordResetNonce))
    assert spent == 1

    async with _open_client() as anonymous:
        reused = await anonymous.post(
            "/v1/auth/reset",
            json={"token": token, "password": _NEXT_PASSWORD},
        )
    assert reused.status_code == 400
    assert reused.json() == {"detail": "This link is invalid or has expired"}


async def test_an_expired_reset_token_is_rejected(client: AsyncClient) -> None:
    await _signup(client, "expired-reset@example.com")
    user = await _user("expired-reset@example.com")
    token = issue_password_reset_token(
        user_id=user.id,
        secret=settings.auth_secret,
        now=datetime.now(timezone.utc) - timedelta(hours=2),
    )
    async with _open_client() as anonymous:
        rejected = await anonymous.post(
            "/v1/auth/reset",
            json={"token": token, "password": _NEXT_PASSWORD},
        )
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "This link is invalid or has expired"}
    user = await _user("expired-reset@example.com")
    assert password_matches(_PASSWORD, user.password_hash)
    assert user.session_version == 0
    async with session_factory() as session:
        stored = await session.scalar(select(func.count()).select_from(PasswordResetNonce))
    assert stored == 0


async def test_forgot_stays_204_when_smtp_is_not_configured(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _signup(client, "quiet@example.com")
    called = {"count": 0}

    async def capture(**kwargs: object) -> None:
        called["count"] += 1

    monkeypatch.setattr("alertify.auth.mail.default_transport.send_mail", capture)
    response = await client.post("/v1/auth/forgot", json={"email": "quiet@example.com"})
    assert response.status_code == 204
    assert called["count"] == 0


async def test_logout_revokes_the_cookie_and_a_missing_cookie_is_204(
    client: AsyncClient,
) -> None:
    await _signup(client)
    old_cookie = client.cookies.get(settings.auth_cookie_name)
    assert isinstance(old_cookie, str)
    logout = await client.post("/v1/auth/logout")
    assert logout.status_code == 204
    user = await _user("ada@example.com")
    assert user.session_version == 1
    async with _open_client() as old:
        old.cookies.set(settings.auth_cookie_name, old_cookie)
        me = await old.get("/v1/auth/me")
    assert me.status_code == 401
    async with _open_client() as anonymous:
        again = await anonymous.post("/v1/auth/logout")
    assert again.status_code == 204


async def test_a_cookie_without_ver_is_version_zero(client: AsyncClient) -> None:
    body = await _signup(client)
    user_id = str(body["user"]["id"])
    now = datetime.now(timezone.utc)
    legacy = jwt.encode(
        {"sub": user_id, "iat": now, "exp": now + timedelta(hours=1)},
        settings.auth_secret,
        algorithm="HS256",
    )
    async with _open_client() as old:
        old.cookies.set(settings.auth_cookie_name, legacy)
        me = await old.get("/v1/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["id"] == user_id


async def test_google_takeover_clears_the_password_and_a_verified_account_does_not(
    client: AsyncClient,
    google_identities: dict[str, GoogleClaims],
) -> None:
    await _begin_signup(client)
    unverified = await _user("ada@example.com")
    old_cookie = issue_token(
        user_id=unverified.id,
        session_version=unverified.session_version,
        secret=settings.auth_secret,
        ttl_seconds=3600,
    )
    google_identities["take"] = GoogleClaims(
        sub="sub-ada",
        email="ada@example.com",
        email_verified=True,
        name="Ada",
    )
    async with _open_client() as other:
        taken = await other.post("/v1/auth/google", json={"credential": "take"})
    assert taken.status_code == 200
    user = await _user("ada@example.com")
    assert user.password_hash is None
    assert user.google_sub == "sub-ada"
    assert user.email_verified_at is not None
    assert user.session_version == 1
    async with _open_client() as old:
        old.cookies.set(settings.auth_cookie_name, old_cookie)
        stale = await old.get("/v1/auth/me")
    assert stale.status_code == 401

    async with session_factory() as session:
        verified = await session.scalar(select(User).where(User.email == "bea@example.com"))
        assert verified is None
    await _signup(client, "bea@example.com")
    async with session_factory() as session:
        row = await session.scalar(select(User).where(User.email == "bea@example.com"))
        assert row is not None
        row.email_verified_at = datetime.now(timezone.utc)
        await session.commit()
    google_identities["bea"] = GoogleClaims(
        sub="sub-bea",
        email="bea@example.com",
        email_verified=True,
        name="Bea",
    )
    refused = await client.post("/v1/auth/google", json={"credential": "bea"})
    assert refused.status_code == 409
    assert refused.json() == {"detail": "Sign in with your password to use this email"}
    user = await _user("bea@example.com")
    assert user.google_sub is None
    assert password_matches(_PASSWORD, user.password_hash)


async def test_google_link_matches_the_signed_in_email_and_keeps_the_cookie(
    client: AsyncClient,
    google_identities: dict[str, GoogleClaims],
) -> None:
    await _signup(client)
    cookie = client.cookies.get(settings.auth_cookie_name)
    google_identities["link"] = GoogleClaims(
        sub="sub-ada",
        email="Ada@Example.com",
        email_verified=True,
        name="Ada",
    )
    linked = await client.post("/v1/auth/google/link", json={"credential": "link"})
    assert linked.status_code == 200
    assert linked.json()["user"]["email"] == "ada@example.com"
    assert "set-cookie" not in linked.headers
    assert client.cookies.get(settings.auth_cookie_name) == cookie
    user = await _user("ada@example.com")
    assert user.google_sub == "sub-ada"
    assert user.email_verified_at is not None
    assert user.session_version == 0
    assert password_matches(_PASSWORD, user.password_hash)
    me = await client.get("/v1/auth/me")
    assert me.status_code == 200

    google_identities["other-email"] = GoogleClaims(
        sub="sub-other",
        email="other@example.com",
        email_verified=True,
        name="Other",
    )
    mismatch = await client.post("/v1/auth/google/link", json={"credential": "other-email"})
    assert mismatch.status_code == 409
    assert mismatch.json() == {"detail": "This Google account uses a different email"}

    google_identities["other-sub"] = GoogleClaims(
        sub="sub-second",
        email="ada@example.com",
        email_verified=True,
        name="Ada",
    )
    conflict = await client.post("/v1/auth/google/link", json={"credential": "other-sub"})
    assert conflict.status_code == 409
    assert conflict.json() == {"detail": "This email is already linked to a different Google account"}

    async with _open_client() as anonymous:
        missing = await anonymous.post("/v1/auth/google/link", json={"credential": "link"})
    assert missing.status_code == 401
    assert missing.json() == {"detail": "Not authenticated"}


async def test_login_limit_does_not_block_a_monitor_read(client: AsyncClient) -> None:
    await _signup(client)
    app.state.limiters.login_ip = PingRateLimiter(per_minute=10, burst=1)
    app.state.limiters.login_email = PingRateLimiter(per_minute=10, burst=10)
    async with _open_client() as logging_in:
        first = await logging_in.post(
            "/v1/auth/login",
            json={"email": "ada@example.com", "password": _PASSWORD},
        )
        second = await logging_in.post(
            "/v1/auth/login",
            json={"email": "ada@example.com", "password": _PASSWORD},
        )
    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json() == {"detail": "Too many requests"}
    assert int(second.headers["retry-after"]) >= 1
    monitors = await client.get("/v1/monitors")
    assert monitors.status_code == 200
    assert monitors.json() == []


async def test_signup_email_cap_does_not_block_a_different_email(client: AsyncClient) -> None:
    app.state.limiters.signup_email = PingRateLimiter(per_second=3 / 3600, burst=1)
    first = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": "ada@example.com", "password": _PASSWORD},
    )
    assert first.status_code == 201
    async with _open_client() as other:
        limited = await other.post(
            "/v1/auth/signup",
            json={"name": "Ada", "email": "Ada@Example.com", "password": _PASSWORD},
        )
        allowed = await other.post(
            "/v1/auth/signup",
            json={"name": "Bea", "email": "bea@example.com", "password": _PASSWORD},
        )
    assert limited.status_code == 429
    assert limited.json() == {"detail": "Too many requests"}
    assert allowed.status_code == 201
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(User))
    assert count == 2


async def test_a_member_cannot_manage_api_keys_or_the_ping_key(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/api-keys", json={"name": "ci"})
    assert created.status_code == 201
    raw_key = created.json()["key"]
    key_id = created.json()["id"]
    async with session_factory() as session:
        member = await session.scalar(select(WorkspaceMember))
        assert member is not None
        member.role = "member"
        await session.commit()
    denied_key = await client.post("/v1/api-keys", json={"name": "another"})
    denied_revoke = await client.post(f"/v1/api-keys/{key_id}/revoke")
    denied_ping = await client.post("/v1/workspace/ping-key")
    assert denied_key.status_code == 403
    assert denied_key.json() == {"detail": "Only an owner can manage API keys."}
    assert denied_revoke.status_code == 403
    assert denied_revoke.json() == {"detail": "Only an owner can manage API keys."}
    assert denied_ping.status_code == 403
    assert denied_ping.json() == {"detail": "Only an owner can change the workspace."}
    async with _open_client() as keyed:
        keyed.headers["Authorization"] = f"Bearer {raw_key}"
        by_key = await keyed.post("/v1/api-keys", json={"name": "from-key"})
    assert by_key.status_code == 403
    listed = await client.get("/v1/api-keys")
    assert listed.status_code == 200
    assert [row["name"] for row in listed.json()] == ["ci"]
    assert listed.json()[0]["revoked_at"] is None


_WRONG_CODE = {"detail": "That code is wrong or has expired"}


async def test_otp_rejects_a_code_that_is_not_six_digits(client: AsyncClient) -> None:
    await _begin_signup(client, "shape@example.com")
    for code in ("12345", "1234567", "12 456", "abcdef", "00012"):
        response = await client.post(
            "/v1/auth/otp",
            json={"email": "shape@example.com", "code": code},
        )
        assert response.status_code == 422, code
        assert "set-cookie" not in response.headers


async def test_wrong_expired_unknown_and_cleared_codes_look_the_same(
    client: AsyncClient,
) -> None:
    await _begin_signup(client, "tries@example.com")
    for _ in range(4):
        wrong = await client.post(
            "/v1/auth/otp",
            json={"email": "tries@example.com", "code": "000000"},
        )
        assert wrong.status_code == 400
        assert wrong.json() == _WRONG_CODE
        assert "set-cookie" not in wrong.headers
    user = await _user("tries@example.com")
    assert user.email_otp_attempts == 4
    assert user.email_verified_at is None
    fifth = await client.post(
        "/v1/auth/otp",
        json={"email": "tries@example.com", "code": "000000"},
    )
    assert fifth.status_code == 400
    assert fifth.json() == _WRONG_CODE
    user = await _user("tries@example.com")
    assert user.email_otp_hash is None
    assert user.email_otp_expires_at is None
    assert user.email_otp_attempts == 0
    cleared = await client.post(
        "/v1/auth/otp",
        json={"email": "tries@example.com", "code": "123456"},
    )
    assert cleared.status_code == 400
    assert cleared.json() == _WRONG_CODE

    await _begin_signup(client, "expired-code@example.com")
    async with session_factory() as session:
        row = await session.scalar(select(User).where(User.email == "expired-code@example.com"))
        assert row is not None
        row.email_otp_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await session.commit()
    expired = await client.post(
        "/v1/auth/otp",
        json={"email": "expired-code@example.com", "code": "123456"},
    )
    unknown = await client.post(
        "/v1/auth/otp",
        json={"email": "missing@example.com", "code": "123456"},
    )
    assert expired.status_code == 400
    assert unknown.status_code == 400
    assert expired.json() == unknown.json() == cleared.json() == _WRONG_CODE
    assert "set-cookie" not in expired.headers
    assert "set-cookie" not in unknown.headers
    still = await _user("expired-code@example.com")
    assert still.email_verified_at is None
    assert still.email_otp_hash is not None


async def test_four_wrong_codes_then_the_right_one_signs_in(client: AsyncClient) -> None:
    await _begin_signup(client, "almost@example.com")
    for _ in range(4):
        wrong = await client.post(
            "/v1/auth/otp",
            json={"email": "almost@example.com", "code": "000000"},
        )
        assert wrong.status_code == 400
    confirmed = await client.post(
        "/v1/auth/otp",
        json={"email": "almost@example.com", "code": "123456"},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["user"]["email"] == "almost@example.com"
    assert settings.auth_cookie_name in confirmed.cookies
    user = await _user("almost@example.com")
    assert user.email_verified_at is not None
    assert user.email_otp_hash is None
    me = await client.get("/v1/auth/me")
    assert me.status_code == 200


async def test_a_code_may_start_with_zero(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("alertify.auth.codes.generate_email_code", lambda: "000123")
    await _begin_signup(client, "zeros@example.com")
    confirmed = await client.post(
        "/v1/auth/otp",
        json={"email": "zeros@example.com", "code": "000123"},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["user"]["email"] == "zeros@example.com"


async def test_resend_replaces_an_unverified_code_and_hides_the_other_cases(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _enable_smtp(monkeypatch)
    codes = iter(["111111", "222222"])
    monkeypatch.setattr("alertify.auth.codes.generate_email_code", lambda: next(codes))
    await _begin_signup(client, "resend@example.com")
    assert "111111" in str(sent[0]["body"])
    assert "15 minutes" in str(sent[0]["html"])
    sent.clear()

    unknown = await client.post("/v1/auth/otp/resend", json={"email": "missing@example.com"})
    assert unknown.status_code == 204
    assert unknown.content == b""
    assert "set-cookie" not in unknown.headers
    assert sent == []

    resent = await client.post(
        "/v1/auth/otp/resend",
        json={"email": " Resend@Example.com "},
    )
    assert resent.status_code == 204
    assert resent.content == b""
    assert "set-cookie" not in resent.headers
    assert len(sent) == 1
    assert sent[0]["subject"] == "Your Alerty code"
    assert "222222" in str(sent[0]["body"])
    assert "222222" in str(sent[0]["html"])
    assert "15 minutes" in str(sent[0]["body"])

    old = await client.post(
        "/v1/auth/otp",
        json={"email": "resend@example.com", "code": "111111"},
    )
    assert old.status_code == 400
    assert old.json() == _WRONG_CODE
    new = await client.post(
        "/v1/auth/otp",
        json={"email": "resend@example.com", "code": "222222"},
    )
    assert new.status_code == 200
    assert settings.auth_cookie_name in new.cookies

    sent.clear()
    verified = await client.post("/v1/auth/otp/resend", json={"email": "resend@example.com"})
    assert verified.status_code == 204
    assert verified.content == b""
    assert sent == []


async def test_resend_without_smtp_still_replaces_the_code(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _begin_signup(client, "resend-quiet@example.com")
    called = {"count": 0}

    async def capture(**kwargs: object) -> None:
        called["count"] += 1

    monkeypatch.setattr("alertify.auth.mail.default_transport.send_mail", capture)
    response = await client.post(
        "/v1/auth/otp/resend",
        json={"email": "resend-quiet@example.com"},
    )
    assert response.status_code == 204
    assert response.content == b""
    assert called["count"] == 0
    user = await _user("resend-quiet@example.com")
    assert user.email_verified_at is None
    assert user.email_otp_hash is not None
    assert user.email_otp_attempts == 0


async def test_login_of_an_unverified_account_sends_a_new_code(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _enable_smtp(monkeypatch)
    codes = iter(["111111", "222222"])
    monkeypatch.setattr("alertify.auth.codes.generate_email_code", lambda: next(codes))
    await _begin_signup(client, "login-code@example.com")
    sent.clear()

    async with _open_client() as anonymous:
        wrong = await anonymous.post(
            "/v1/auth/login",
            json={"email": "login-code@example.com", "password": "wrong-password"},
        )
    assert wrong.status_code == 401
    assert wrong.json() == {"detail": "Invalid email or password"}
    assert "set-cookie" not in wrong.headers
    assert sent == []

    async with _open_client() as anonymous:
        right = await anonymous.post(
            "/v1/auth/login",
            json={"email": " login-code@example.com ", "password": _PASSWORD},
        )
    assert right.status_code == 403
    assert right.json() == {"detail": "Enter the code sent to your email"}
    assert "set-cookie" not in right.headers
    assert len(sent) == 1
    assert sent[0]["subject"] == "Your Alerty code"
    assert "222222" in str(sent[0]["body"])
    assert "15 minutes" in str(sent[0]["body"])

    async with _open_client() as anonymous:
        old = await anonymous.post(
            "/v1/auth/otp",
            json={"email": "login-code@example.com", "code": "111111"},
        )
        assert old.status_code == 400
        new = await anonymous.post(
            "/v1/auth/otp",
            json={"email": "login-code@example.com", "code": "222222"},
        )
    assert new.status_code == 200
    assert settings.auth_cookie_name in new.cookies


async def test_the_raw_code_is_not_logged(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG):
        await _begin_signup(client, "quiet-code@example.com")
    assert "123456" not in caplog.text


async def test_resend_email_cap_does_not_spend_forgot(client: AsyncClient) -> None:
    await _begin_signup(client, "resend-cap@example.com")
    app.state.limiters.otp_resend_email = PingRateLimiter(per_second=3 / 3600, burst=1)
    app.state.limiters.otp_resend_ip = PingRateLimiter(per_minute=1_000_000, burst=1_000_000)
    first = await client.post(
        "/v1/auth/otp/resend",
        json={"email": "resend-cap@example.com"},
    )
    second = await client.post(
        "/v1/auth/otp/resend",
        json={"email": "Resend-Cap@Example.com"},
    )
    other = await client.post("/v1/auth/otp/resend", json={"email": "other@example.com"})
    forgot = await client.post("/v1/auth/forgot", json={"email": "resend-cap@example.com"})
    assert first.status_code == 204
    assert second.status_code == 429
    assert second.json() == {"detail": "Too many requests"}
    assert other.status_code == 204
    assert forgot.status_code == 204


def test_resend_budgets_match_forgot() -> None:
    from services.api.limits import production_limiters

    limiters = production_limiters()
    assert limiters.otp_resend_ip._capacity == limiters.forgot_ip._capacity == 5
    assert limiters.otp_resend_email._capacity == limiters.forgot_email._capacity == 3
    assert limiters.otp_resend_ip._rate == limiters.forgot_ip._rate
    assert limiters.otp_resend_email._rate == limiters.forgot_email._rate
