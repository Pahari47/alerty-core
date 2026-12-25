"""Point every test at alertify_test before the app engine is created.

The dev database named alertify is never migrated or truncated. A connection
to it is used only to create the empty alertify_test database.
"""

from __future__ import annotations

import os
import subprocess
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE_URL = "postgresql+asyncpg://alertify:alertify@localhost:5432/alertify_test"
_ADMIN_URL = "postgresql://alertify:alertify@localhost:5432/alertify"
_TEST_DATABASE_NAME = "alertify_test"

os.environ["DATABASE_URL"] = TEST_DATABASE_URL
# Empty REDIS_URL keeps the suite on in-process limits and Postgres polling.
# Set this before alertify.config is imported.
os.environ["REDIS_URL"] = ""
os.environ["AUTH_SECRET"] = "test-only-auth-secret-do-not-use-prod"
os.environ["AUTH_COOKIE_NAME"] = "alertify_session"
os.environ["AUTH_TOKEN_TTL_SECONDS"] = "1209600"
os.environ["ENVIRONMENT"] = "development"
os.environ["GOOGLE_CLIENT_ID"] = "test-google-client-id"
# Billing stays off unless a test sets the process settings. Empty values
# keep checkout from using a key that may exist only in a local env file.
os.environ["DODO_PAYMENTS_API_KEY"] = ""
os.environ["DODO_PAYMENTS_WEBHOOK_KEY"] = ""
os.environ["DODO_PAYMENTS_BASE_URL"] = "https://test.dodopayments.com"
os.environ["DODO_PRODUCT_PRO_MONTHLY"] = ""
os.environ["DODO_PRODUCT_PRO_YEARLY"] = ""
os.environ["DODO_PRODUCT_MAX_MONTHLY"] = ""
os.environ["DODO_PRODUCT_MAX_YEARLY"] = ""
# Mail stays off unless a test sets the process settings. Empty values keep
# signup and password reset from opening a real SMTP connection.
os.environ["SMTP_HOST"] = ""
os.environ["SMTP_FROM"] = ""

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

if make_url(TEST_DATABASE_URL).database != _TEST_DATABASE_NAME:
    raise RuntimeError("Tests refuse to use a database other than alertify_test")

import psycopg
import pytest
from httpx import ASGITransport, AsyncClient

from alertify.db.session import engine, session_factory
from alertify.notifications.channels import _url as _channel_url
from services.api.limits import open_limiters
from services.api.main import app


@pytest.fixture(scope="session", autouse=True)
def migrate_test_database() -> None:
    _ensure_postgres()
    _create_test_database()
    _run_alembic("upgrade", "head")


@pytest.fixture(scope="session", autouse=True)
async def _dispose_engine(migrate_test_database: None) -> AsyncIterator[None]:
    yield
    await engine.dispose()


@pytest.fixture(autouse=True)
async def clean_database(migrate_test_database: None) -> AsyncIterator[None]:
    async with session_factory() as session:
        current = await session.scalar(text("SELECT current_database()"))
        if current != _TEST_DATABASE_NAME:
            raise RuntimeError(f"Refusing to truncate database {current!r}")
        await session.execute(
            text("TRUNCATE TABLE users, workspaces, billing_events CASCADE")
        )
        await session.commit()
    yield


@pytest.fixture(autouse=True)
def _clear_dependency_overrides() -> Iterator[None]:
    yield
    app.dependency_overrides.clear()


_SIGNUP_CODE = "123456"


@pytest.fixture(autouse=True)
def _fixed_email_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """Password signup tests confirm this code. A test can replace the function."""
    monkeypatch.setattr("alertify.auth.codes.generate_email_code", lambda: _SIGNUP_CODE)


@pytest.fixture(autouse=True)
def _open_api_limits() -> None:
    """Production budgets stay in the app. Tests use a bucket that does not trip."""
    app.state.limiters = open_limiters()


@pytest.fixture(autouse=True)
def _public_channel_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    """Channel saves must not look up real DNS. A test can pass its own resolver."""
    monkeypatch.setattr(_channel_url, "resolver", lambda _host: ["1.1.1.1"])


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with _open_client() as async_client:
        yield async_client


class _ApiClient(AsyncClient):
    """Fill a missing monitor project with the account's Default project.

    HTTP creates require a project. Tests that do not care which project
    they use omit the field. A body that sets ``project_id``, including null,
    is sent unchanged.
    """

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._default_project_id: str | None = None

    async def post(self, url: str, **kwargs: object) -> object:
        body = kwargs.get("json")
        if isinstance(body, dict) and _is_monitor_create(url) and "project_id" not in body:
            project_id = await self._lookup_default_project(kwargs.get("headers"))
            if project_id is not None:
                kwargs["json"] = {**body, "project_id": project_id}
        return await super().post(url, **kwargs)

    async def _lookup_default_project(self, headers: object) -> str | None:
        if self._default_project_id is not None:
            return self._default_project_id
        response = await super().get("/v1/projects", headers=headers)
        if response.status_code != 200:
            return None
        rows = response.json()
        if not isinstance(rows, list):
            return None
        for row in rows:
            if isinstance(row, dict) and row.get("name") == "Default" and isinstance(row.get("id"), str):
                self._default_project_id = row["id"]
                return self._default_project_id
        return None


def _is_monitor_create(url: object) -> bool:
    path = str(url).split("?", 1)[0]
    if path.endswith("/"):
        path = path[:-1]
    return path == "/v1/monitors" or path.endswith("/v1/monitors")


def _open_client() -> AsyncClient:
    return _ApiClient(transport=ASGITransport(app=app), base_url="http://test")


async def confirm_signup(client: AsyncClient, email: str) -> dict[str, object]:
    """Confirm the fixed signup code and return the auth JSON.

    The code is the one ``_fixed_email_code`` installs. It is not read from
    the signup response.
    """
    response = await client.post(
        "/v1/auth/otp",
        json={"email": email, "code": _SIGNUP_CODE},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


async def disable_default_email_channel(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    """Turn off the signup email channel so a test can own the alert set.

    The channel stays in the workspace. Delivery tests that add their own
    channels call this so the extra address is not part of the queue.
    """
    from sqlalchemy import select

    from alertify.db.models.delivery import Channel

    rows = (
        await session.scalars(
            select(Channel).where(
                Channel.workspace_id == workspace_id,
                Channel.name == "Email",
                Channel.type == "email",
            )
        )
    ).all()
    for row in rows:
        row.enabled = False


def _ensure_postgres() -> None:
    if _postgres_ready():
        return
    subprocess.run(
        ["docker", "compose", "up", "-d", "postgres"],
        cwd=BACKEND_ROOT,
        check=True,
    )
    for _ in range(30):
        if _postgres_ready():
            return
        time.sleep(1)
    raise RuntimeError("Postgres did not become ready")


def _postgres_ready() -> bool:
    try:
        with psycopg.connect(_ADMIN_URL, connect_timeout=2) as conn:
            conn.execute("SELECT 1")
        return True
    except psycopg.OperationalError:
        return False


def _create_test_database() -> None:
    with psycopg.connect(_ADMIN_URL, autocommit=True) as conn:
        current = conn.execute("SELECT current_database()").fetchone()
        if current is None or current[0] == _TEST_DATABASE_NAME:
            raise RuntimeError("Refusing to create the test database from the wrong session")
        exists = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s",
            (_TEST_DATABASE_NAME,),
        ).fetchone()
        if exists is None:
            conn.execute("CREATE DATABASE alertify_test")


def _run_alembic(*args: str) -> None:
    database = make_url(os.environ["DATABASE_URL"]).database
    if database != _TEST_DATABASE_NAME:
        raise RuntimeError(f"Refusing to run alembic against {database}")
    subprocess.run(
        [str(BACKEND_ROOT / "venv" / "bin" / "alembic"), *args],
        cwd=BACKEND_ROOT,
        env=os.environ.copy(),
        check=True,
    )
