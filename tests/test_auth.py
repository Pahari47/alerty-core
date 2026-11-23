"""Auth HTTP contract, password storage, and Google account linking."""

from __future__ import annotations

import socket
import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from alertify.auth.errors import GoogleTokenError, InvalidCredentials
from alertify.auth.google import GoogleClaims, verify_google_id_token
from alertify.auth.passwords import password_matches
from alertify.auth.service import _context, _require_context, load_user_context, signup
from alertify.auth.tokens import issue_token
from alertify.config import settings
from alertify.db.models.enums import MemberRole
from alertify.db.models.identity import User, Workspace, WorkspaceMember
from alertify.db.models.plan import Plan
from alertify.db.session import session_factory
from alertify.workspaces import workspace_name_for
from services.api.deps import get_google_verifier
from services.api.main import app
from tests.conftest import _open_client, confirm_signup

_PASSWORD = "correct-horse"


def test_workspace_name_is_cut_to_200_characters() -> None:
    assert workspace_name_for("Ada") == "Ada's workspace"
    assert workspace_name_for("  Ada  ") == "Ada's workspace"
    stored = workspace_name_for("A" * 200)
    assert stored == ("A" * 188) + "'s workspace"
    assert len(stored) == 200
    assert workspace_name_for("A" * 189) == ("A" * 188) + "'s workspace"


def test_google_certificate_lookup_uses_ipv4(monkeypatch: pytest.MonkeyPatch) -> None:
    families: list[int] = []

    def capture(host, port, family=0, type=0, proto=0, flags=0):
        families.append(family)
        return []

    monkeypatch.setattr("alertify.auth.google._original_getaddrinfo", capture)

    def fake_verify(token, request, audience=None, clock_skew_in_seconds=0):
        socket.getaddrinfo("www.googleapis.com", 443)
        return {
            "iss": "https://accounts.google.com",
            "aud": audience,
            "sub": "sub-1",
            "email": "ada@example.com",
            "email_verified": True,
        }

    monkeypatch.setattr("alertify.auth.google.id_token.verify_oauth2_token", fake_verify)
    verify_google_id_token("token", "client-id")
    socket.getaddrinfo("www.googleapis.com", 443)
    assert families == [socket.AF_INET, 0]


def test_google_token_verification_does_not_call_google(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_verify(token, request, audience=None, clock_skew_in_seconds=0):
        assert token == "header.payload.sig"
        assert audience == "client-id"
        return {
            "iss": "https://accounts.google.com",
            "aud": audience,
            "sub": "sub-1",
            "email": "ada@example.com",
            "email_verified": True,
            "name": "Ada",
            "picture": "https://lh3.googleusercontent.com/a/ada",
        }

    monkeypatch.setattr("alertify.auth.google.id_token.verify_oauth2_token", fake_verify)
    claims = verify_google_id_token("header.payload.sig", "client-id")
    assert claims == GoogleClaims(
        sub="sub-1",
        email="ada@example.com",
        email_verified=True,
        name="Ada",
        picture="https://lh3.googleusercontent.com/a/ada",
    )


def test_google_token_rejects_bad_issuer_audience_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payloads: list[dict[str, object] | Exception] = []

    def fake_verify(token, request, audience=None, clock_skew_in_seconds=0):
        item = payloads.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr("alertify.auth.google.id_token.verify_oauth2_token", fake_verify)

    payloads.append(
        {
            "iss": "accounts.google.com",
            "aud": "client-id",
            "sub": "sub-1",
            "email": "ada@example.com",
            "email_verified": True,
        }
    )
    accepted = verify_google_id_token("token", "client-id")
    assert accepted.sub == "sub-1"
    assert accepted.name is None

    payloads.append(
        {
            "iss": "https://evil.example",
            "aud": "client-id",
            "sub": "sub-1",
            "email": "ada@example.com",
            "email_verified": True,
        }
    )
    with pytest.raises(GoogleTokenError):
        verify_google_id_token("token", "client-id")

    payloads.append(
        {
            "iss": "https://accounts.google.com",
            "aud": "other-client",
            "sub": "sub-1",
            "email": "ada@example.com",
            "email_verified": True,
        }
    )
    with pytest.raises(GoogleTokenError):
        verify_google_id_token("token", "client-id")

    payloads.append(ValueError("bad token"))
    with pytest.raises(GoogleTokenError):
        verify_google_id_token("token", "client-id")


@pytest.fixture
def google_identities() -> dict[str, GoogleClaims]:
    identities: dict[str, GoogleClaims] = {}

    def verify(credential: str, client_id: str) -> GoogleClaims:
        assert client_id == settings.google_client_id
        try:
            return identities[credential]
        except KeyError as exc:
            raise GoogleTokenError("bad token") from exc

    app.dependency_overrides[get_google_verifier] = lambda: verify
    return identities


async def test_health(client: AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_signup_stores_hash_creates_owner_workspace_and_cookie(
    client: AsyncClient,
) -> None:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "  Ada  ", "email": "  Ada@Example.com  ", "password": _PASSWORD},
    )
    assert response.status_code == 201
    assert response.json() == {"email": "ada@example.com"}
    assert "set-cookie" not in response.headers
    assert _PASSWORD not in response.text
    assert "123456" not in response.text
    assert "password_hash" not in response.text
    assert "google_sub" not in response.text

    stored = await _user("ada@example.com")
    assert stored is not None
    assert stored.email_verified_at is None
    assert stored.email_otp_hash is not None
    assert stored.email_otp_hash != "123456"
    assert len(stored.email_otp_hash) == 64
    assert stored.email_otp_expires_at is not None
    assert stored.email_otp_attempts == 0

    confirmed = await client.post(
        "/v1/auth/otp",
        json={"email": "ada@example.com", "code": "123456"},
    )
    assert confirmed.status_code == 200
    body = confirmed.json()
    assert set(body) == {"user", "workspace"}
    assert set(body["user"]) == {"id", "email", "name", "picture_url"}
    assert body["user"]["picture_url"] is None
    assert set(body["workspace"]) == {"id", "name", "role", "plan_name"}
    assert body["user"]["email"] == "ada@example.com"
    assert body["user"]["name"] == "Ada"
    assert body["workspace"]["name"] == "Ada's workspace"
    assert body["workspace"]["role"] == "owner"
    assert body["workspace"]["plan_name"] == "Free"
    assert _PASSWORD not in confirmed.text
    assert "123456" not in confirmed.text

    token = _assert_session_cookie(confirmed, secure=False)
    payload = jwt.decode(token, settings.auth_secret, algorithms=["HS256"])
    assert set(payload) == {"sub", "ver", "iat", "exp"}
    assert payload["sub"] == body["user"]["id"]
    assert payload["ver"] == 0

    me = await client.get("/v1/auth/me")
    assert me.status_code == 200
    assert me.json() == body

    counts = await _counts()
    assert counts == {"users": 1, "workspaces": 1, "memberships": 1}
    user = await _user("ada@example.com")
    assert user is not None
    assert user.password_hash is not None
    assert user.password_hash != _PASSWORD
    assert _PASSWORD not in user.password_hash
    assert user.password_hash.startswith("$argon2id$")
    assert password_matches(_PASSWORD, user.password_hash)
    assert user.google_sub is None
    assert user.picture_url is None
    membership = await _memberships()
    assert membership == [("owner", "Ada's workspace")]
    projects = await client.get("/v1/projects")
    assert projects.status_code == 200
    assert [row["name"] for row in projects.json()] == ["Default"]
    assert "ping_key" not in projects.json()[0]
    assert isinstance(projects.json()[0]["badge_token"], str)
    assert isinstance(projects.json()[0]["badge_url"], str)
    channels = await client.get("/v1/channels")
    assert channels.status_code == 200
    assert len(channels.json()) == 1
    channel = channels.json()[0]
    assert channel["name"] == "Email"
    assert channel["type"] == "email"
    assert channel["enabled"] is True
    assert channel["config"] == {"to": "ada@example.com"}
    assert channel["alert_mode"] == "down_and_recovery"
    verified = await _user("ada@example.com")
    assert verified is not None
    assert verified.email_verified_at is not None
    assert verified.email_otp_hash is None
    assert verified.email_otp_expires_at is None
    assert verified.email_otp_attempts == 0


async def test_duplicate_signup_is_conflict_and_does_not_create_a_workspace(
    client: AsyncClient,
) -> None:
    payload = {"name": "Ada", "email": "Ada@Example.com", "password": _PASSWORD}
    first = await client.post("/v1/auth/signup", json=payload)
    assert first.status_code == 201
    before = await _counts()

    async with _open_client() as other:
        second = await other.post(
            "/v1/auth/signup",
            json={**payload, "email": "ada@example.com"},
        )
    assert second.status_code == 409
    assert second.json() == {"detail": "Log in with that email, or reset the password."}
    assert "set-cookie" not in second.headers
    assert await _counts() == before


async def test_signup_validation_does_not_create_a_user(client: AsyncClient) -> None:
    base = {"name": "Ada", "email": "ada@example.com", "password": _PASSWORD}
    short = await client.post("/v1/auth/signup", json={**base, "password": "short"})
    long = await client.post("/v1/auth/signup", json={**base, "password": "x" * 129})
    blank = await client.post("/v1/auth/signup", json={**base, "name": "   "})
    bad_email = await client.post("/v1/auth/signup", json={**base, "email": "not-an-email"})
    assert short.status_code == 422
    assert long.status_code == 422
    assert blank.status_code == 422
    assert bad_email.status_code == 422
    assert "detail" in short.json()
    assert await _counts() == {"users": 0, "workspaces": 0, "memberships": 0}


async def test_long_name_workspace_fits_the_column(client: AsyncClient) -> None:
    name = "A" * 200
    response = await client.post(
        "/v1/auth/signup",
        json={"name": name, "email": "long@example.com", "password": _PASSWORD},
    )
    assert response.status_code == 201
    assert response.json() == {"email": "long@example.com"}
    confirmed = await confirm_signup(client, "long@example.com")
    user = confirmed["user"]
    workspace = confirmed["workspace"]
    assert isinstance(user, dict)
    assert isinstance(workspace, dict)
    assert user["name"] == name
    assert workspace["name"] == ("A" * 188) + "'s workspace"
    assert len(str(workspace["name"])) == 200


async def test_login_success_and_uniform_failures(client: AsyncClient) -> None:
    signup_response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": "ada@example.com", "password": _PASSWORD},
    )
    assert signup_response.status_code == 201
    created = await confirm_signup(client, "ada@example.com")

    async with _open_client() as logging_in:
        success = await logging_in.post(
            "/v1/auth/login",
            json={"email": "  Ada@Example.com ", "password": _PASSWORD},
        )
        assert success.status_code == 200
        assert success.json() == created
        _assert_session_cookie(success, secure=False)
        me = await logging_in.get("/v1/auth/me")
        assert me.status_code == 200
        assert me.json() == created

    google_only = GoogleClaims(
        sub="google-only-sub",
        email="pat@example.com",
        email_verified=True,
        name="Pat",
    )
    app.dependency_overrides[get_google_verifier] = lambda: (
        lambda credential, client_id: google_only
    )
    async with _open_client() as google_client:
        created_google = await google_client.post(
            "/v1/auth/google",
            json={"credential": "google-only"},
        )
        assert created_google.status_code == 200

    failures = []
    for email, password in (
        ("ada@example.com", "wrong-password"),
        ("missing@example.com", _PASSWORD),
        ("pat@example.com", _PASSWORD),
        ("ada@example.com", ""),
    ):
        async with _open_client() as anonymous:
            response = await anonymous.post(
                "/v1/auth/login",
                json={"email": email, "password": password},
            )
        failures.append(response)

    assert {item.status_code for item in failures} == {401}
    assert {item.json()["detail"] for item in failures} == {"Invalid email or password"}
    assert all(item.json() == failures[0].json() for item in failures)
    assert all("set-cookie" not in item.headers for item in failures)


async def test_google_new_user_then_same_sub_does_not_create_another_workspace(
    client: AsyncClient,
    google_identities: dict[str, GoogleClaims],
) -> None:
    google_identities["new"] = GoogleClaims(
        sub="sub-pat",
        email="pat.doe@example.com",
        email_verified=True,
        name="   ",
        picture="https://lh3.googleusercontent.com/a/pat",
    )
    first = await client.post("/v1/auth/google", json={"credential": "new"})
    assert first.status_code == 200
    body = first.json()
    assert body["user"]["email"] == "pat.doe@example.com"
    assert body["user"]["name"] == "pat.doe"
    assert body["workspace"] == {
        "id": body["workspace"]["id"],
        "name": "pat.doe's workspace",
        "role": "owner",
        "plan_name": "Free",
    }
    _assert_session_cookie(first, secure=False)
    me = await client.get("/v1/auth/me")
    assert me.status_code == 200
    assert me.json() == body
    user = await _user("pat.doe@example.com")
    assert user is not None
    assert user.password_hash is None
    assert user.google_sub == "sub-pat"
    assert user.picture_url == "https://lh3.googleusercontent.com/a/pat"
    assert body["user"]["picture_url"] == "https://lh3.googleusercontent.com/a/pat"
    assert await _counts() == {"users": 1, "workspaces": 1, "memberships": 1}
    projects = await client.get("/v1/projects")
    assert [row["name"] for row in projects.json()] == ["Default"]
    assert "ping_key" not in projects.json()[0]
    assert isinstance(projects.json()[0]["badge_token"], str)
    channels = await client.get("/v1/channels")
    assert channels.status_code == 200
    assert len(channels.json()) == 1
    assert channels.json()[0]["name"] == "Email"
    assert channels.json()[0]["type"] == "email"
    assert channels.json()[0]["enabled"] is True
    assert channels.json()[0]["config"] == {"to": "pat.doe@example.com"}
    assert channels.json()[0]["alert_mode"] == "down_and_recovery"

    google_identities["again"] = GoogleClaims(
        sub="sub-pat",
        email="other@example.com",
        email_verified=True,
        name="Someone Else",
        picture="http://example.com/not-https",
    )
    async with _open_client() as other:
        second = await other.post("/v1/auth/google", json={"credential": "again"})
    assert second.status_code == 200
    assert second.json()["user"]["id"] == body["user"]["id"]
    assert second.json()["user"]["email"] == "pat.doe@example.com"
    assert second.json()["user"]["name"] == "pat.doe"
    assert second.json()["user"]["picture_url"] == "https://lh3.googleusercontent.com/a/pat"
    assert second.json()["workspace"]["id"] == body["workspace"]["id"]
    assert await _counts() == {"users": 1, "workspaces": 1, "memberships": 1}
    assert [row["name"] for row in (await client.get("/v1/projects")).json()] == ["Default"]
    assert len((await client.get("/v1/channels")).json()) == 1


async def test_google_links_existing_email_and_rejects_a_different_sub(
    client: AsyncClient,
    google_identities: dict[str, GoogleClaims],
) -> None:
    signup_response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada Lovelace", "email": "ada@example.com", "password": _PASSWORD},
    )
    assert signup_response.status_code == 201
    assert signup_response.json() == {"email": "ada@example.com"}
    assert "set-cookie" not in signup_response.headers
    before = await _counts()
    created_user = await _user("ada@example.com")
    assert created_user is not None
    assert created_user.email_verified_at is None

    google_identities["link"] = GoogleClaims(
        sub="sub-ada",
        email="Ada@Example.com",
        email_verified=True,
        name="Someone Else",
    )
    linked = await client.post("/v1/auth/google", json={"credential": "link"})
    assert linked.status_code == 200
    assert linked.json()["user"]["id"] == str(created_user.id)
    assert linked.json()["user"]["name"] == "Ada Lovelace"
    assert linked.json()["workspace"]["name"] == "Ada Lovelace's workspace"
    assert await _counts() == before
    user = await _user("ada@example.com")
    assert user is not None
    assert user.google_sub == "sub-ada"
    assert user.name == "Ada Lovelace"
    assert user.password_hash is None
    assert user.email_verified_at is not None
    assert user.session_version == 1

    google_identities["other"] = GoogleClaims(
        sub="sub-other",
        email="ada@example.com",
        email_verified=True,
        name="Ada Lovelace",
    )
    conflict = await client.post("/v1/auth/google", json={"credential": "other"})
    assert conflict.status_code == 409
    assert conflict.json() == {
        "detail": "This email is already linked to a different Google account"
    }
    assert await _counts() == before
    user = await _user("ada@example.com")
    assert user is not None
    assert user.google_sub == "sub-ada"
    assert [row["name"] for row in (await client.get("/v1/projects")).json()] == ["Default"]


async def test_google_rejects_unverified_email_bad_token_and_missing_config(
    client: AsyncClient,
    google_identities: dict[str, GoogleClaims],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    google_identities["unverified"] = GoogleClaims(
        sub="sub-1",
        email="ada@example.com",
        email_verified=False,
        name="Ada",
    )
    unverified = await client.post("/v1/auth/google", json={"credential": "unverified"})
    assert unverified.status_code == 400
    assert unverified.json() == {"detail": "Google account email is not verified"}

    bad = await client.post("/v1/auth/google", json={"credential": "not-a-real-token"})
    assert bad.status_code == 401
    assert bad.json() == {"detail": "Google sign-in failed"}
    assert await _counts() == {"users": 0, "workspaces": 0, "memberships": 0}

    def fail_if_called(credential: str, client_id: str) -> GoogleClaims:
        raise AssertionError("Google verifier should not run when it is not configured")

    app.dependency_overrides[get_google_verifier] = lambda: fail_if_called
    monkeypatch.setattr(settings, "google_client_id", "")
    unconfigured = await client.post("/v1/auth/google", json={"credential": "anything"})
    assert unconfigured.status_code == 503
    assert unconfigured.json() == {"detail": "Google sign-in is not configured"}


async def test_logout_then_me_is_unauthenticated(client: AsyncClient) -> None:
    await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": "ada@example.com", "password": _PASSWORD},
    )
    await confirm_signup(client, "ada@example.com")
    logout = await client.post("/v1/auth/logout")
    assert logout.status_code == 204
    assert logout.content == b""
    flags = _cookie_flags(logout.headers["set-cookie"])
    assert "httponly" in flags
    assert "samesite=lax" in flags
    assert "path=/" in flags
    assert "max-age=0" in flags
    assert "secure" not in flags
    me = await client.get("/v1/auth/me")
    assert me.status_code == 401
    assert me.json() == {"detail": "Not authenticated"}


async def test_logout_without_a_cookie_is_204() -> None:
    async with _open_client() as anonymous:
        response = await anonymous.post("/v1/auth/logout")
    assert response.status_code == 204
    assert response.content == b""


async def test_me_without_a_cookie_is_unauthenticated() -> None:
    async with _open_client() as anonymous:
        response = await anonymous.get("/v1/auth/me")
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}


async def test_me_rejects_invalid_expired_and_deleted_user(client: AsyncClient) -> None:
    await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": "ada@example.com", "password": _PASSWORD},
    )
    confirmed = await confirm_signup(client, "ada@example.com")
    confirmed_user = confirmed["user"]
    assert isinstance(confirmed_user, dict)
    user_id = uuid.UUID(str(confirmed_user["id"]))

    async with _open_client() as anonymous:
        anonymous.cookies.set(settings.auth_cookie_name, "not-a-jwt")
        invalid = await anonymous.get("/v1/auth/me")
    assert invalid.status_code == 401
    assert invalid.json() == {"detail": "Not authenticated"}

    expired = issue_token(
        user_id=user_id,
        secret=settings.auth_secret,
        ttl_seconds=60,
        now=datetime.now(timezone.utc) - timedelta(days=30),
    )
    async with _open_client() as anonymous:
        anonymous.cookies.set(settings.auth_cookie_name, expired)
        stale = await anonymous.get("/v1/auth/me")
    assert stale.status_code == 401

    async with session_factory() as session:
        user = await session.get(User, user_id)
        assert user is not None
        await session.delete(user)
        await session.commit()
    gone = await client.get("/v1/auth/me")
    assert gone.status_code == 401
    assert gone.json() == {"detail": "Not authenticated"}


async def test_cookie_is_secure_outside_development(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": "ada@example.com", "password": _PASSWORD},
    )
    assert response.status_code == 201
    assert "set-cookie" not in response.headers
    confirmed = await client.post(
        "/v1/auth/otp",
        json={"email": "ada@example.com", "code": "123456"},
    )
    assert confirmed.status_code == 200
    _assert_session_cookie(confirmed, secure=True)


async def test_load_prefers_owner_then_oldest_membership() -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "ada@example.com", _PASSWORD)
        older = datetime.now(timezone.utc) - timedelta(days=2)
        member_workspace_id = uuid.uuid4()
        plan_id = await session.scalar(select(Plan.id).where(Plan.is_default.is_(True)))
        assert plan_id is not None
        session.add(
            Workspace(id=member_workspace_id, name="Older member workspace", plan_id=plan_id)
        )
        session.add(
            WorkspaceMember(
                workspace_id=member_workspace_id,
                user_id=created.user.id,
                role=MemberRole.MEMBER.value,
                created_at=older,
            )
        )
        await session.flush()
        preferred = await load_user_context(session, created.user.id)
        assert preferred is not None
        assert preferred.role == "owner"
        assert preferred.plan_name == "Free"
        assert preferred.workspace.id == created.workspace.id

        older_owner_id = uuid.uuid4()
        session.add(Workspace(id=older_owner_id, name="Older owner workspace", plan_id=plan_id))
        session.add(
            WorkspaceMember(
                workspace_id=older_owner_id,
                user_id=created.user.id,
                role=MemberRole.OWNER.value,
                created_at=older + timedelta(days=1),
            )
        )
        await session.flush()
        preferred = await load_user_context(session, created.user.id)
        assert preferred is not None
        assert preferred.role == "owner"
        assert preferred.plan_name == "Free"
        assert preferred.workspace.id == older_owner_id
        await session.rollback()


async def test_missing_plan_does_not_invent_a_name() -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "ada@example.com", _PASSWORD)
        workspace = Workspace(
            id=uuid.uuid4(),
            name="Orphan",
            plan_id=uuid.uuid4(),
        )
        assert await _context(session, created.user, workspace, created.role) is None
        with pytest.raises(InvalidCredentials):
            await _require_context(session, created.user, workspace, created.role)
        await session.rollback()


async def test_blank_password_hash_is_rejected() -> None:
    async with session_factory() as session:
        session.add(User(email="blank@example.com", name="Ada", password_hash="  "))
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()


def test_cors_allows_credentials_for_configured_origins() -> None:
    middleware = next(
        item for item in app.user_middleware if item.cls.__name__ == "CORSMiddleware"
    )
    assert middleware.kwargs["allow_credentials"] is True
    assert middleware.kwargs["allow_origins"] == list(settings.cors_origins)
    assert "*" not in middleware.kwargs["allow_origins"]


def _assert_session_cookie(response, *, secure: bool) -> str:
    header = response.headers["set-cookie"]
    assert header.startswith(f"{settings.auth_cookie_name}=")
    flags = _cookie_flags(header)
    assert "httponly" in flags
    assert "samesite=lax" in flags
    assert "path=/" in flags
    assert f"max-age={settings.auth_token_ttl_seconds}" in flags
    assert ("secure" in flags) is secure
    return response.cookies[settings.auth_cookie_name]


def _cookie_flags(header: str) -> set[str]:
    return {part.strip().lower() for part in header.split(";")[1:]}


async def _counts() -> dict[str, int]:
    async with session_factory() as session:
        return {
            "users": await session.scalar(select(func.count()).select_from(User)) or 0,
            "workspaces": await session.scalar(select(func.count()).select_from(Workspace)) or 0,
            "memberships": await session.scalar(
                select(func.count()).select_from(WorkspaceMember)
            )
            or 0,
        }


async def _user(email: str) -> User | None:
    async with session_factory() as session:
        return await session.scalar(select(User).where(User.email == email))


async def _memberships() -> list[tuple[str, str]]:
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(WorkspaceMember.role, Workspace.name).join(
                    Workspace,
                    Workspace.id == WorkspaceMember.workspace_id,
                )
            )
        ).all()
    return [(role, name) for role, name in rows]
