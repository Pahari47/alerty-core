"""Point every test at alertify_test before the app engine is created.

The dev database named alertify is never migrated or truncated. A connection
to it is used only to create the empty alertify_test database.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE_URL = "postgresql+asyncpg://alertify:alertify@localhost:5432/alertify_test"
_ADMIN_URL = "postgresql://alertify:alertify@localhost:5432/alertify"
_TEST_DATABASE_NAME = "alertify_test"

os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["AUTH_SECRET"] = "test-only-auth-secret-do-not-use-prod"
os.environ["AUTH_COOKIE_NAME"] = "alertify_session"
os.environ["AUTH_TOKEN_TTL_SECONDS"] = "1209600"
os.environ["ENVIRONMENT"] = "development"
os.environ["GOOGLE_CLIENT_ID"] = "test-google-client-id"

from sqlalchemy import text
from sqlalchemy.engine import make_url

if make_url(TEST_DATABASE_URL).database != _TEST_DATABASE_NAME:
    raise RuntimeError("Tests refuse to use a database other than alertify_test")

import psycopg
import pytest
from httpx import ASGITransport, AsyncClient

from alertify.db.session import engine, session_factory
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
        await session.execute(text("TRUNCATE TABLE users, workspaces CASCADE"))
        await session.commit()
    yield


@pytest.fixture(autouse=True)
def _clear_dependency_overrides() -> Iterator[None]:
    yield
    app.dependency_overrides.clear()


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with _open_client() as async_client:
        yield async_client


def _open_client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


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
