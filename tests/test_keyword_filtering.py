"""Keyword filtering on a POST of the success URL."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from alertify.db.models.delivery import Event
from alertify.db.models.enums import PingKind
from alertify.db.session import session_factory
from alertify.pings import PingRateLimiter
from alertify.pings.keywords import classify_filtered_success
from services.ingest.main import app as ingest_app
from tests.conftest import confirm_signup

_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_FILTERED = {
    "keyword_filtering": True,
    "failure_keywords": "disk full",
    "success_keywords": "Backup successful",
    "start_keywords": "run started",
    "keyword_no_match": "failure",
}


@pytest.fixture(autouse=True)
def _fresh_limiter() -> Iterator[None]:
    ingest_app.state.limiter = PingRateLimiter()
    ingest_app.state.ip_limiter = PingRateLimiter(per_minute=1_000_000, burst=1_000_000)
    ingest_app.state.process_limiter = PingRateLimiter(per_minute=1_000_000, burst=1_000_000)
    yield


@pytest.fixture
async def ingest() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=ingest_app)
    async with AsyncClient(transport=transport, base_url="http://ingest") as client:
        yield client


def test_keyword_match_trims_pieces_and_checks_failure_first() -> None:
    lists = {
        "failure_keywords": " disk full , , boom ",
        "success_keywords": "Backup successful, ok",
        "start_keywords": " run started ",
    }
    assert classify_filtered_success(
        **lists,
        keyword_no_match="failure",
        stored_body="Backup successful but disk full",
    ) is PingKind.FAIL
    assert classify_filtered_success(
        **lists,
        keyword_no_match="failure",
        stored_body="Backup successful",
    ) is PingKind.SUCCESS
    assert classify_filtered_success(
        **lists,
        keyword_no_match="failure",
        stored_body="backup successful",
    ) is PingKind.FAIL
    assert classify_filtered_success(
        **lists,
        keyword_no_match="failure",
        stored_body="run started",
    ) is PingKind.START
    assert classify_filtered_success(
        **lists,
        keyword_no_match="failure",
        stored_body="nothing",
    ) is PingKind.FAIL
    assert classify_filtered_success(
        **lists,
        keyword_no_match="ignore",
        stored_body="nothing",
    ) is PingKind.IGNORED
    assert classify_filtered_success(
        **lists,
        keyword_no_match="ignore",
        stored_body=None,
    ) is PingKind.IGNORED
    assert classify_filtered_success(
        failure_keywords=" , , ",
        success_keywords="",
        start_keywords="",
        keyword_no_match="ignore",
        stored_body="disk full",
    ) is PingKind.IGNORED
    assert classify_filtered_success(
        failure_keywords="",
        success_keywords="Backup successful",
        start_keywords="Backup",
        keyword_no_match="failure",
        stored_body="Backup successful",
    ) is PingKind.SUCCESS


async def _signup(client: AsyncClient, email: str) -> None:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    await confirm_signup(client, email)


async def _open_monitor(client: AsyncClient, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "Nightly backup",
        "grace_period_seconds": 300,
        "schedule": _INTERVAL,
    }
    payload.update(overrides)
    response = await client.post("/v1/monitors", json=payload)
    assert response.status_code == 201, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


async def _monitor(client: AsyncClient, monitor_id: object) -> dict[str, object]:
    response = await client.get(f"/v1/monitors/{monitor_id}")
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, dict)
    return body


async def _pings(client: AsyncClient, monitor_id: object) -> list[dict[str, object]]:
    response = await client.get(f"/v1/monitors/{monitor_id}/pings")
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list)
    return body


async def _incidents(client: AsyncClient, monitor_id: object) -> list[dict[str, object]]:
    response = await client.get(f"/v1/monitors/{monitor_id}/incidents")
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, dict)
    incidents = body["incidents"]
    assert isinstance(incidents, list)
    return incidents


async def _event_types(monitor_id: uuid.UUID) -> list[str]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Event.type)
                .where(Event.monitor_id == monitor_id)
                .order_by(Event.created_at, Event.id)
            )
        ).all()
        return list(rows)


async def _down_events(monitor_id: uuid.UUID) -> int:
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(Event)
            .where(
                Event.monitor_id == monitor_id,
                Event.type == "monitor.down",
            )
        )
        return int(count or 0)


async def test_success_and_failure_keywords_with_no_match_failure(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "keyword-fail@example.com")
    created = await _open_monitor(client, **_FILTERED)
    token = str(created["ping_token"])
    monitor_id = uuid.UUID(str(created["id"]))

    success = await ingest.post(f"/ping/{token}", content=b"Backup successful")
    assert success.status_code == 200
    assert success.text == "ok\n"
    up = await _monitor(client, monitor_id)
    assert up["status"] == "up"

    missed = await ingest.post(f"/ping/{token}", content=b"disk full")
    assert missed.status_code == 200
    down = await _monitor(client, monitor_id)
    assert down["status"] == "down"
    incidents = await _incidents(client, monitor_id)
    assert len(incidents) == 1
    assert incidents[0]["resolved_at"] is None

    both = await ingest.post(f"/ping/{token}", content=b"Backup successful but disk full")
    assert both.status_code == 200
    still = await _monitor(client, monitor_id)
    assert still["status"] == "down"
    assert len(await _incidents(client, monitor_id)) == 1
    assert await _down_events(monitor_id) == 1

    pings = await _pings(client, monitor_id)
    assert [row["kind"] for row in pings] == ["fail", "fail", "success"]
    assert pings[0]["body"] == "Backup successful but disk full"
    assert pings[1]["body"] == "disk full"
    assert pings[2]["body"] == "Backup successful"


async def test_ingest_post_with_no_keyword_match_is_a_failure(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "keyword-nomatch-fail@example.com")
    created = await _open_monitor(client, **_FILTERED)
    token = str(created["ping_token"])
    monitor_id = created["id"]

    missed = await ingest.post(f"/ping/{token}", content=b"nothing here")
    assert missed.status_code == 200
    down = await _monitor(client, monitor_id)
    assert down["status"] == "down"
    assert down["last_ping_at"] is None
    pings = await _pings(client, monitor_id)
    assert pings[0]["kind"] == "fail"
    assert pings[0]["body"] == "nothing here"
    incidents = await _incidents(client, monitor_id)
    assert len(incidents) == 1
    assert incidents[0]["resolved_at"] is None


async def test_no_match_ignore_leaves_status_and_an_open_start(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "keyword-ignore@example.com")
    created = await _open_monitor(client, **{**_FILTERED, "keyword_no_match": "ignore"})
    token = str(created["ping_token"])
    monitor_id = created["id"]

    started = await ingest.post(f"/ping/{token}/start")
    assert started.status_code == 200
    before = await _monitor(client, monitor_id)
    assert before["status"] == "new"
    assert before["running"] is True
    assert before["last_ping_at"] is None

    ignored = await ingest.post(f"/ping/{token}", content=b"nothing here")
    assert ignored.status_code == 200
    after = await _monitor(client, monitor_id)
    assert after["status"] == "new"
    assert after["running"] is True
    assert after["last_ping_at"] is None
    assert after["next_expected_at"] == before["next_expected_at"]
    assert await _incidents(client, monitor_id) == []
    assert await _event_types(uuid.UUID(str(monitor_id))) == []

    pings = await _pings(client, monitor_id)
    assert pings[0]["kind"] == "ignored"
    assert pings[0]["body"] == "nothing here"
    assert pings[0]["duration_ms"] is None
    assert pings[1]["kind"] == "start"
    assert pings[1]["duration_ms"] is None

    marked = await ingest.post(f"/ping/{token}", content=b"Backup successful")
    assert marked.status_code == 200
    up = await _monitor(client, monitor_id)
    assert up["status"] == "up"
    assert up["last_ping_at"] is not None

    quiet = await ingest.post(f"/ping/{token}", content=b"still nothing")
    assert quiet.status_code == 200
    stayed = await _monitor(client, monitor_id)
    assert stayed["status"] == "up"
    assert stayed["last_ping_at"] == up["last_ping_at"]
    assert stayed["next_expected_at"] == up["next_expected_at"]
    assert stayed["running"] is False
    latest = await _pings(client, monitor_id)
    assert latest[0]["kind"] == "ignored"
    assert latest[0]["duration_ms"] is None
    assert await _incidents(client, monitor_id) == []
    assert await _event_types(uuid.UUID(str(monitor_id))) == ["ping.received"]


async def test_filtering_off_post_is_success_even_with_stored_keywords(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "keyword-off@example.com")
    created = await _open_monitor(
        client,
        keyword_filtering=False,
        failure_keywords="disk full",
        success_keywords="Backup successful",
        start_keywords="run started",
        keyword_no_match="ignore",
    )
    assert created["keyword_filtering"] is False
    assert created["failure_keywords"] == "disk full"
    assert created["success_keywords"] == "Backup successful"
    assert created["start_keywords"] == "run started"
    assert created["keyword_no_match"] == "ignore"
    token = str(created["ping_token"])
    monitor_id = created["id"]

    response = await ingest.post(f"/ping/{token}", content=b"disk full")
    assert response.status_code == 200
    body = await _monitor(client, monitor_id)
    assert body["status"] == "up"
    pings = await _pings(client, monitor_id)
    assert pings[0]["kind"] == "success"
    assert pings[0]["body"] == "disk full"
    assert await _incidents(client, monitor_id) == []


async def test_post_start_still_means_start_while_filtering_is_on(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "keyword-start@example.com")
    created = await _open_monitor(client, **_FILTERED)
    token = str(created["ping_token"])
    monitor_id = created["id"]

    started = await ingest.post(f"/ping/{token}/start", content=b"disk full")
    assert started.status_code == 200
    body = await _monitor(client, monitor_id)
    assert body["status"] == "new"
    assert body["running"] is True
    assert body["last_ping_at"] is None
    assert body["next_expected_at"] is not None
    assert await _incidents(client, monitor_id) == []
    pings = await _pings(client, monitor_id)
    assert pings[0]["kind"] == "start"
    assert pings[0]["body"] == "disk full"
    assert await _event_types(uuid.UUID(str(monitor_id))) == []

    again = await ingest.post(f"/ping/{token}/start", content=b"Backup successful")
    assert again.status_code == 200
    still = await _monitor(client, monitor_id)
    assert still["status"] == "new"
    assert still["running"] is True
    assert (await _pings(client, monitor_id))[0]["kind"] == "start"


async def test_start_keyword_records_a_start(client: AsyncClient, ingest: AsyncClient) -> None:
    await _signup(client, "keyword-start-word@example.com")
    created = await _open_monitor(client, **_FILTERED)
    token = str(created["ping_token"])
    monitor_id = created["id"]

    response = await ingest.post(f"/ping/{token}", content=b"run started")
    assert response.status_code == 200
    body = await _monitor(client, monitor_id)
    assert body["status"] == "new"
    assert body["running"] is True
    assert body["last_ping_at"] is None
    assert body["next_expected_at"] is not None
    pings = await _pings(client, monitor_id)
    assert pings[0]["kind"] == "start"
    assert pings[0]["duration_ms"] is None
    assert await _incidents(client, monitor_id) == []
    assert await _event_types(uuid.UUID(str(monitor_id))) == []


async def test_get_and_head_stay_success_when_filtering_is_on(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "keyword-get@example.com")
    created = await _open_monitor(client, **_FILTERED, only_post=False)
    token = str(created["ping_token"])
    monitor_id = created["id"]

    head = await ingest.head(f"/ping/{token}")
    assert head.status_code == 200
    after_head = await _monitor(client, monitor_id)
    assert after_head["status"] == "up"

    got = await ingest.get(f"/ping/{token}")
    assert got.status_code == 200
    after_get = await _monitor(client, monitor_id)
    assert after_get["status"] == "up"
    assert [row["kind"] for row in await _pings(client, monitor_id)] == ["success", "success"]


async def test_fail_log_and_exit_code_keep_the_path(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "keyword-path@example.com")
    logged_monitor = await _open_monitor(client, name="Log", **_FILTERED)
    log_token = str(logged_monitor["ping_token"])
    logged = await ingest.post(f"/ping/{log_token}/log", content=b"disk full")
    assert logged.status_code == 200
    assert (await _monitor(client, logged_monitor["id"]))["status"] == "new"
    assert (await _pings(client, logged_monitor["id"]))[0]["kind"] == "log"
    assert await _incidents(client, logged_monitor["id"]) == []

    failed_monitor = await _open_monitor(client, name="Fail", **_FILTERED)
    fail_token = str(failed_monitor["ping_token"])
    failed = await ingest.post(f"/ping/{fail_token}/fail", content=b"Backup successful")
    assert failed.status_code == 200
    assert (await _monitor(client, failed_monitor["id"]))["status"] == "down"
    fail_pings = await _pings(client, failed_monitor["id"])
    assert fail_pings[0]["kind"] == "fail"
    assert fail_pings[0]["exit_code"] is None
    assert len(await _incidents(client, failed_monitor["id"])) == 1

    coded = await _open_monitor(client, name="Code", **_FILTERED)
    code_token = str(coded["ping_token"])
    zero = await ingest.post(f"/ping/{code_token}/0", content=b"disk full")
    assert zero.status_code == 200
    assert (await _monitor(client, coded["id"]))["status"] == "up"
    zero_ping = (await _pings(client, coded["id"]))[0]
    assert zero_ping["kind"] == "success"
    assert zero_ping["exit_code"] == 0
    one = await ingest.post(f"/ping/{code_token}/1", content=b"Backup successful")
    assert one.status_code == 200
    assert (await _monitor(client, coded["id"]))["status"] == "down"
    one_ping = (await _pings(client, coded["id"]))[0]
    assert one_ping["kind"] == "fail"
    assert one_ping["exit_code"] == 1


async def test_slug_post_uses_the_same_keywords(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _signup(client, "keyword-slug@example.com")
    generated = await client.post("/v1/workspace/ping-key")
    assert generated.status_code == 201
    project = await client.post("/v1/projects", json={"name": "Ops"})
    assert project.status_code == 201
    project_body = project.json()
    created = await _open_monitor(
        client,
        project_id=project_body["id"],
        slug="nightly",
        **_FILTERED,
    )
    key = str(generated.json()["ping_key"])
    monitor_id = created["id"]

    success = await ingest.post(f"/ping/{key}/nightly", content=b"Backup successful")
    assert success.status_code == 200
    assert (await _monitor(client, monitor_id))["status"] == "up"

    missed = await ingest.post(f"/ping/{key}/nightly", content=b"disk full")
    assert missed.status_code == 200
    assert (await _monitor(client, monitor_id))["status"] == "down"
    assert len(await _incidents(client, monitor_id)) == 1

    ignored = await client.patch(
        f"/v1/monitors/{monitor_id}",
        json={"keyword_no_match": "ignore"},
    )
    assert ignored.status_code == 200
    before = await _monitor(client, monitor_id)
    quiet = await ingest.post(f"/ping/{key}/nightly", content=b"nothing here")
    assert quiet.status_code == 200
    after = await _monitor(client, monitor_id)
    assert after["status"] == "down"
    assert after["last_ping_at"] == before["last_ping_at"]
    assert after["next_expected_at"] == before["next_expected_at"]
    assert (await _pings(client, monitor_id))[0]["kind"] == "ignored"
    assert len(await _incidents(client, monitor_id)) == 1
