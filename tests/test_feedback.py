"""POST /v1/feedback stores one trimmed message for the caller."""

from __future__ import annotations

import uuid
from datetime import datetime

from httpx import AsyncClient
from sqlalchemy import func, select

from alertify.db.models.feedback import Feedback
from alertify.db.session import session_factory
from alertify.pings.rate_limit import PingRateLimiter
from services.api.main import app
from tests.conftest import _open_client

_PASSWORD = "correct-horse"
_READ_ONLY = "This API key is read-only."


async def _signup(client: AsyncClient) -> dict[str, object]:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": "ada@example.com", "password": _PASSWORD},
    )
    assert response.status_code == 201
    body = response.json()
    assert isinstance(body, dict)
    return body


async def _count() -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(Feedback)) or 0)


async def test_feedback_stores_trimmed_message_for_the_caller(client: AsyncClient) -> None:
    created = await _signup(client)
    response = await client.post("/v1/feedback", json={"message": "  The chart is hard to read.  "})
    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"id", "created_at"}
    assert "chart" not in response.text
    datetime.fromisoformat(body["created_at"])
    row_id = uuid.UUID(body["id"])

    async with session_factory() as session:
        row = await session.get(Feedback, row_id)
    assert row is not None
    assert row.message == "The chart is hard to read."
    assert str(row.workspace_id) == created["workspace"]["id"]
    assert str(row.user_id) == created["user"]["id"]
    assert datetime.fromisoformat(body["created_at"]) == row.created_at
    assert await _count() == 1


async def test_blank_and_too_long_feedback_store_nothing(client: AsyncClient) -> None:
    await _signup(client)
    payloads: list[dict[str, object] | None] = [
        {},
        {"message": ""},
        {"message": "   "},
        {"message": "\n\t "},
        {"message": "a" * 4001},
        {"message": "  " + ("a" * 4001) + "  "},
        {"message": None},
        {"message": 12},
    ]
    for payload in payloads:
        response = await client.post("/v1/feedback", json=payload)
        assert response.status_code == 422, payload
    malformed = await client.post(
        "/v1/feedback",
        content=b"not-json",
        headers={"content-type": "application/json"},
    )
    assert malformed.status_code == 422
    assert await _count() == 0


async def test_feedback_accepts_exactly_4000_characters(client: AsyncClient) -> None:
    await _signup(client)
    message = "a" * 4000
    response = await client.post("/v1/feedback", json={"message": f"\n{message}\t"})
    assert response.status_code == 201
    assert set(response.json()) == {"id", "created_at"}
    async with session_factory() as session:
        stored = await session.scalar(select(Feedback.message))
    assert stored == message
    assert len(stored) == 4000


async def test_feedback_requires_authentication(client: AsyncClient) -> None:
    response = await client.post("/v1/feedback", json={"message": "hello"})
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
    assert await _count() == 0


async def test_read_only_key_cannot_post_feedback(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post(
        "/v1/api-keys",
        json={"name": "Reader", "access": "read"},
    )
    assert created.status_code == 201
    raw = created.json()["key"]
    async with _open_client() as bearer:
        denied = await bearer.post(
            "/v1/feedback",
            json={"message": "please change the chart"},
            headers={"Authorization": f"Bearer {raw}"},
        )
    assert denied.status_code == 403
    assert denied.json() == {"detail": _READ_ONLY}
    assert "chart" not in denied.text
    assert await _count() == 0


async def test_feedback_user_bucket_blocks_the_second_post(client: AsyncClient) -> None:
    await _signup(client)
    app.state.limiters.feedback_user = PingRateLimiter(per_second=1 / 3600, burst=1)
    first = await client.post("/v1/feedback", json={"message": "first note"})
    second = await client.post("/v1/feedback", json={"message": "second note"})
    assert first.status_code == 201
    assert second.status_code == 429
    assert second.json() == {"detail": "Too many requests"}
    assert int(second.headers["retry-after"]) >= 1
    async with session_factory() as session:
        messages = list(await session.scalars(select(Feedback.message)))
    assert messages == ["first note"]
