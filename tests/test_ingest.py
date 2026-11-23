"""Ping ingest HTTP. Requests go to the ingest app, not the dashboard API."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from alertify.auth.service import signup
from alertify.config import settings
from alertify.db.models.delivery import Channel, Event
from alertify.db.models.identity import Workspace
from alertify.db.models.monitoring import Badge, Incident, Monitor, Ping
from alertify.db.models.plan import Plan
from alertify.db.session import session_factory
from alertify.monitors import create_monitor
from alertify.notifications import deliver_one, enqueue_one, send
from alertify.pings import PingRateLimiter
from services.ingest.main import app as ingest_app
from tests.conftest import confirm_signup, disable_default_email_channel

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}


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


async def _new_monitor(
    email: str,
    *,
    grace: int = 300,
    only_post: bool = False,
) -> tuple[uuid.UUID, str]:
    async with session_factory() as session:
        created = await signup(session, "Ada", email, _PASSWORD)
        monitor = await create_monitor(
            session,
            created.workspace.id,
            name="Nightly backup",
            grace_period_seconds=grace,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=datetime.now(UTC),
            only_post=only_post,
        )
        monitor_id = monitor.id
        token = monitor.ping_token
        await session.commit()
    return monitor_id, token


async def _set_only_post(monitor_id: uuid.UUID, only_post: bool) -> None:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        monitor.only_post = only_post
        await session.commit()


async def _stored(monitor_id: uuid.UUID) -> dict[str, object]:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        return {
            "status": monitor.status,
            "next_expected_at": monitor.next_expected_at,
            "last_ping_at": monitor.last_ping_at,
        }


async def _kinds(monitor_id: uuid.UUID) -> list[str]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Ping.kind)
                .where(Ping.monitor_id == monitor_id)
                .order_by(Ping.received_at, Ping.id)
            )
        ).all()
        return list(rows)


async def _ping_count(monitor_id: uuid.UUID) -> int:
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(Ping).where(Ping.monitor_id == monitor_id)
        )
        return int(count or 0)


async def _runs(
    monitor_id: uuid.UUID,
) -> list[tuple[str, uuid.UUID | None, int | None]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Ping)
                .where(Ping.monitor_id == monitor_id)
                .order_by(Ping.received_at, Ping.id)
            )
        ).all()
        return [(row.kind, row.rid, row.duration_ms) for row in rows]


async def _bodies(monitor_id: uuid.UUID) -> list[tuple[str, str | None]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Ping)
                .where(Ping.monitor_id == monitor_id)
                .order_by(Ping.received_at, Ping.id)
            )
        ).all()
        return [(row.kind, row.body) for row in rows]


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


async def _open_incident_count(monitor_id: uuid.UUID) -> int:
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(Incident)
            .where(
                Incident.monitor_id == monitor_id,
                Incident.resolved_at.is_(None),
            )
        )
        return int(count or 0)


async def _open_incident_ids(monitor_id: uuid.UUID) -> list[uuid.UUID]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Incident.id)
                .where(
                    Incident.monitor_id == monitor_id,
                    Incident.resolved_at.is_(None),
                )
                .order_by(Incident.started_at, Incident.id)
            )
        ).all()
        return list(rows)


async def _coded(monitor_id: uuid.UUID) -> list[dict[str, object]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Ping)
                .where(Ping.monitor_id == monitor_id)
                .order_by(Ping.received_at, Ping.id)
            )
        ).all()
        return [
            {
                "id": row.id,
                "kind": row.kind,
                "exit_code": row.exit_code,
                "body": row.body,
                "rid": row.rid,
                "duration_ms": row.duration_ms,
                "received_at": row.received_at,
            }
            for row in rows
        ]


async def _down_payloads(monitor_id: uuid.UUID) -> list[dict[str, object]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Event)
                .where(
                    Event.monitor_id == monitor_id,
                    Event.type == "monitor.down",
                )
                .order_by(Event.created_at, Event.id)
            )
        ).all()
        return [dict(row.payload) for row in rows]


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_success_on_a_new_monitor(ingest: AsyncClient, method: str) -> None:
    monitor_id, token = await _new_monitor(f"success-{method.lower()}@example.com")
    response = await ingest.request(method, f"/ping/{token}")
    assert response.status_code == 200
    assert response.text == "ok\n"
    assert response.headers["content-type"].startswith("text/plain")
    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert await _kinds(monitor_id) == ["success"]


async def test_start_after_success_keeps_the_monitor_up(ingest: AsyncClient) -> None:
    grace = 300
    monitor_id, token = await _new_monitor("start@example.com", grace=grace)
    success = await ingest.post(f"/ping/{token}")
    assert success.status_code == 200
    before = datetime.now(UTC)
    response = await ingest.post(f"/ping/{token}/start")
    after = datetime.now(UTC)
    assert response.status_code == 200
    assert response.text == "ok\n"
    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert await _kinds(monitor_id) == ["success", "start"]
    expected = stored["next_expected_at"]
    assert isinstance(expected, datetime)
    slack = timedelta(seconds=5)
    assert before + timedelta(seconds=grace) - slack <= expected
    assert expected <= after + timedelta(seconds=grace) + slack


async def test_fail_on_an_up_monitor_opens_one_incident(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("fail@example.com")
    up = await ingest.post(f"/ping/{token}")
    assert up.status_code == 200
    response = await ingest.post(f"/ping/{token}/fail")
    assert response.status_code == 200
    assert response.text == "ok\n"
    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert await _open_incident_count(monitor_id) == 1


async def test_unknown_token_returns_404_and_inserts_no_ping(ingest: AsyncClient) -> None:
    token = "not-a-real-ping-token-0123456789"
    assert len(token) >= 32
    response = await ingest.post(f"/ping/{token}")
    assert response.status_code == 404
    assert response.text == "Ping token not found\n"
    assert token not in response.text
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(Ping))
        assert count == 0


async def test_third_immediate_success_is_rate_limited(ingest: AsyncClient) -> None:
    ingest_app.state.limiter = PingRateLimiter(per_minute=60, burst=2)
    monitor_id, token = await _new_monitor("limited@example.com")
    first = await ingest.post(f"/ping/{token}")
    second = await ingest.post(f"/ping/{token}")
    third = await ingest.post(f"/ping/{token}")
    assert first.status_code == 200
    assert first.text == "ok\n"
    assert second.status_code == 200
    assert second.text == "ok\n"
    assert third.status_code == 429
    assert third.text == "Too many pings\n"
    assert third.headers["content-type"].startswith("text/plain")
    assert int(third.headers["retry-after"]) >= 1
    assert await _ping_count(monitor_id) == 2


async def test_health_returns_ok_without_a_token(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Used(PingRateLimiter):
        def allow(self, key: str) -> bool:
            raise AssertionError("health used the limiter")

    ingest_app.state.limiter = _Used()

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("health opened a database session")

    monkeypatch.setattr("services.ingest.main.session_factory", fail_open)
    response = await ingest.get("/health")
    assert response.status_code == 200
    assert response.text == "ok\n"
    assert response.headers["content-type"].startswith("text/plain")


async def test_robots_txt_disallows_crawlers_and_inserts_no_ping(
    ingest: AsyncClient,
) -> None:
    response = await ingest.get("/robots.txt")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.text == "User-agent: *\nDisallow: /\n"
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(Ping))
        assert count == 0


async def test_valid_token_succeeds_without_a_session_cookie(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("nocookie@example.com")
    assert "alertify_session" not in ingest.cookies
    response = await ingest.get(f"/ping/{token}")
    assert response.status_code == 200
    assert response.text == "ok\n"
    stored = await _stored(monitor_id)
    assert stored["status"] == "up"


_BODY_CAP = 102400
_OUR_LOGGERS = (
    "services.ingest",
    "alertify.pings",
    "alertify.monitors",
    "alertify.notifications",
)
_SLACK_URL = "https://hooks.slack.com/services/T00/B00/secret"
_TELEGRAM_TOKEN = "123456:ABC-DEF"
_WEBHOOK_URL = "https://ops.example.com/hooks/alertify"


class _Capture:
    """Records channel sends. It does not dial out and it does not log."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.emails: list[dict[str, Any]] = []

    async def request(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> Any:
        self.requests.append({"method": method, "url": url, "json": json})
        return type("Response", (), {"status_code": 200})()

    async def send_mail(self, **kwargs: Any) -> None:
        self.emails.append(kwargs)


def _our_logs(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith(_OUR_LOGGERS)
    )


@pytest.mark.parametrize(
    ("path", "kind"),
    [("", "success"), ("/start", "start"), ("/fail", "fail"), ("/log", "log")],
)
async def test_post_stores_the_body(ingest: AsyncClient, path: str, kind: str) -> None:
    monitor_id, token = await _new_monitor(f"store-{kind}@example.com")
    response = await ingest.post(f"/ping/{token}{path}", content="note")
    assert response.status_code == 200
    assert response.text == "ok\n"
    assert await _bodies(monitor_id) == [(kind, "note")]


@pytest.mark.parametrize(
    ("path", "kind"),
    [("", "success"), ("/start", "start"), ("/fail", "fail")],
)
async def test_get_stores_a_null_body(ingest: AsyncClient, path: str, kind: str) -> None:
    monitor_id, token = await _new_monitor(f"get-{kind}@example.com")
    response = await ingest.request("GET", f"/ping/{token}{path}", content=b"ignore-me")
    assert response.status_code == 200
    assert response.text == "ok\n"
    assert await _bodies(monitor_id) == [(kind, None)]


async def test_post_body_drops_nul_and_invalid_utf8(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("nul@example.com")
    kept = await ingest.post(f"/ping/{token}/log", content=b"a\x00b\xffc")
    empty = await ingest.post(f"/ping/{token}/start", content=b"\x00\xff")
    assert kept.status_code == 200
    assert empty.status_code == 200
    assert await _bodies(monitor_id) == [("log", "abc"), ("start", None)]


async def test_post_body_is_stored_at_the_cap(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("capped@example.com")
    response = await ingest.post(f"/ping/{token}/log", content=b"x" * (_BODY_CAP + 50))
    assert response.status_code == 200
    assert response.text == "ok\n"
    assert await _bodies(monitor_id) == [("log", "x" * _BODY_CAP)]


async def test_cap_drops_a_character_split_at_the_boundary(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("split@example.com")
    # The cap lands on the first byte of U+00E9, so that character is dropped.
    payload = b"a" * (_BODY_CAP - 1) + "é".encode() + b"TAIL"
    response = await ingest.post(f"/ping/{token}/log", content=payload)
    assert response.status_code == 200
    stored = await _bodies(monitor_id)
    assert stored == [("log", "a" * (_BODY_CAP - 1))]
    assert stored[0][1] is not None
    assert "TAIL" not in stored[0][1]


async def test_log_ping_is_listed_and_leaves_state(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    signed = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": "log-list@example.com", "password": _PASSWORD},
    )
    assert signed.status_code == 201
    await confirm_signup(client, "log-list@example.com")
    created = await client.post("/v1/monitors", json={
        "name": "Nightly backup",
        "grace_period_seconds": 300,
        "schedule": _INTERVAL,
    })
    assert created.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    token = str(created.json()["ping_token"])

    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    assert (await ingest.post(f"/ping/{token}/fail")).status_code == 200
    before = await _stored(monitor_id)
    events_before = await _event_types(monitor_id)
    assert before["status"] == "down"
    assert await _open_incident_count(monitor_id) == 1
    assert events_before.count("monitor.down") == 1
    assert "monitor.recovered" not in events_before

    logged = await ingest.post(f"/ping/{token}/log", content="still running")
    assert logged.status_code == 200
    assert logged.text == "ok\n"
    assert logged.headers["content-type"].startswith("text/plain")

    after = await _stored(monitor_id)
    assert after["status"] == before["status"]
    assert after["next_expected_at"] == before["next_expected_at"]
    assert after["last_ping_at"] == before["last_ping_at"]
    assert await _open_incident_count(monitor_id) == 1
    assert await _event_types(monitor_id) == events_before

    listed = await client.get(f"/v1/monitors/{monitor_id}/pings")
    assert listed.status_code == 200
    rows = listed.json()
    assert [row["kind"] for row in rows] == ["log", "fail", "success"]
    assert rows[0]["body"] == "still running"
    assert set(rows[0]) == {
        "id",
        "kind",
        "received_at",
        "body",
        "duration_ms",
        "exit_code",
    }
    assert rows[0]["duration_ms"] is None
    assert rows[0]["exit_code"] is None
    assert "rid" not in rows[0]
    assert rows[1]["body"] is None
    assert rows[1]["duration_ms"] is None
    assert rows[1]["exit_code"] is None
    assert rows[2]["body"] is None
    assert rows[2]["duration_ms"] is None
    assert rows[2]["exit_code"] is None

    missing_get = await ingest.get(f"/ping/{token}/log")
    assert missing_get.status_code != 200
    assert missing_get.text != "ok\n"
    assert await _ping_count(monitor_id) == 3


async def test_unknown_log_token_is_plain_404(
    ingest: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    token = "not-a-real-ping-token-0123456789"
    with caplog.at_level(logging.DEBUG):
        response = await ingest.post(f"/ping/{token}/log", content="secret-body")
    assert response.status_code == 404
    assert response.text == "Ping token not found\n"
    assert "secret-body" not in response.text
    assert "secret-body" not in caplog.text
    assert token not in response.text


async def test_log_shares_the_per_token_limit(ingest: AsyncClient) -> None:
    ingest_app.state.limiter = PingRateLimiter(per_minute=60, burst=2)
    monitor_id, token = await _new_monitor("log-limit@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    assert (await ingest.post(f"/ping/{token}/log", content="one")).status_code == 200
    third = await ingest.post(f"/ping/{token}/log", content="two")
    assert third.status_code == 429
    assert third.text == "Too many pings\n"
    assert third.headers["content-type"].startswith("text/plain")
    assert await _ping_count(monitor_id) == 2


async def test_fail_body_is_stored_and_sent_without_being_logged(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", 2525)
    monkeypatch.setattr(settings, "smtp_username", "mailer")
    monkeypatch.setattr(settings, "smtp_password", "smtp-secret")
    monkeypatch.setattr(settings, "smtp_from", "alerts@example.com")
    monkeypatch.setattr(settings, "smtp_starttls", True)

    monitor_id, token = await _new_monitor("fail-body@example.com")
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        workspace_id = monitor.workspace_id
        await disable_default_email_channel(session, workspace_id)
        for name, channel_type, config in (
            ("Mail", "email", {"to": "ada@example.com"}),
            ("Slack", "slack", {"webhook_url": _SLACK_URL}),
            ("Telegram", "telegram", {"bot_token": _TELEGRAM_TOKEN, "chat_id": "42"}),
            ("Hook", "webhook", {"url": _WEBHOOK_URL}),
        ):
            session.add(
                Channel(
                    workspace_id=workspace_id,
                    name=name,
                    type=channel_type,
                    config=config,
                    enabled=True,
                )
            )
        await session.commit()

    capture = _Capture()

    async def sender(message: Any, channel: Channel) -> None:
        await send(message, channel, capture)

    with caplog.at_level(logging.DEBUG):
        response = await ingest.post(f"/ping/{token}/fail", content="disk full")
        assert response.status_code == 200
        assert response.text == "ok\n"
        assert await _bodies(monitor_id) == [("fail", "disk full")]

        async with session_factory() as session:
            event = await session.scalar(
                select(Event).where(
                    Event.monitor_id == monitor_id,
                    Event.type == "monitor.down",
                )
            )
            assert event is not None
            assert event.payload["body"] == "disk full"
            assert token not in json.dumps(event.payload)
            now = datetime.now(timezone.utc)
            await session.rollback()

        async with session_factory() as session:
            queued = await enqueue_one(session, now)
            assert queued is not None
            await session.commit()

        delivered = 0
        while delivered < 4:
            async with session_factory() as session:
                note = await deliver_one(session, now, sender=sender)
                assert note is not None
                await session.commit()
            delivered += 1
        async with session_factory() as session:
            assert await deliver_one(session, now, sender=sender) is None
            await session.rollback()

    assert "disk full" not in caplog.text
    assert "disk full" not in _our_logs(caplog)
    assert token not in _our_logs(caplog)

    assert len(capture.emails) == 1
    mail = capture.emails[0]["body"]
    assert isinstance(mail, str)
    assert mail.startswith("Down: Nightly backup\nTime: ")
    assert "Last ping:\ndisk full" in mail
    assert "UTC" in mail
    assert token not in mail
    assert capture.emails[0]["subject"] == "Down: Nightly backup"
    assert "disk full" in str(capture.emails[0]["html"])
    assert token not in str(capture.emails[0]["html"])

    slack = next(item for item in capture.requests if item["url"] == _SLACK_URL)
    telegram = next(item for item in capture.requests if "api.telegram.org" in item["url"])
    hook = next(item for item in capture.requests if item["url"] == _WEBHOOK_URL)
    assert slack["json"]["text"] == "Down: Nightly backup"
    sections = [
        block["text"]["text"]
        for block in slack["json"]["attachments"][0]["blocks"]
        if block["type"] == "section" and "text" in block
    ]
    assert sections == ["disk full"]
    assert telegram["json"]["parse_mode"] == "HTML"
    assert "disk full" in telegram["json"]["text"]
    assert token not in slack["json"]["text"]
    assert token not in telegram["json"]["text"]
    assert hook["json"]["body"] == "disk full"
    assert token not in json.dumps(hook["json"])
    assert "disk full" in hook["json"]["body"]


_SAMPLE_RID = "550e8400-e29b-41d4-a716-446655440000"
_BAD_RID_QUERIES: list[list[tuple[str, str]]] = [
    [("rid", "")],
    [("rid", "{" + _SAMPLE_RID + "}")],
    [("rid", _SAMPLE_RID.replace("-", ""))],
    [("rid", _SAMPLE_RID), ("rid", _SAMPLE_RID)],
    [("rid", " " + _SAMPLE_RID)],
    [("rid", _SAMPLE_RID + " ")],
    [("rid", "not-a-uuid")],
]
_RID_ROUTES = (
    ("GET", ""),
    ("POST", ""),
    ("GET", "/start"),
    ("POST", "/start"),
    ("GET", "/fail"),
    ("POST", "/fail"),
    ("POST", "/log"),
    ("GET", "/0"),
    ("POST", "/0"),
    ("GET", "/1"),
    ("POST", "/1"),
)


async def test_bad_rid_returns_400_and_does_not_read_the_monitor(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor_id, token = await _new_monitor("bad-rid@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    before = await _stored(monitor_id)
    count = await _ping_count(monitor_id)
    ingest_app.state.limiter = PingRateLimiter(per_minute=60, burst=200)

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("bad rid opened a database session")

    monkeypatch.setattr("services.ingest.main.session_factory", fail_open)
    unknown = "not-a-real-ping-token-0123456789"
    for method, path in _RID_ROUTES:
        for query in _BAD_RID_QUERIES:
            response = await ingest.request(
                method,
                f"/ping/{token}{path}",
                params=query,
                content=b"secret-body",
            )
            assert response.status_code == 400
            assert response.text == "Invalid rid\n"
            assert response.headers["content-type"].startswith("text/plain")
            assert "secret-body" not in response.text
    unknown_response = await ingest.post(
        f"/ping/{unknown}",
        params=[("rid", "")],
    )
    assert unknown_response.status_code == 400
    assert unknown_response.text == "Invalid rid\n"

    monkeypatch.undo()
    assert await _stored(monitor_id) == before
    assert await _ping_count(monitor_id) == count


async def test_bad_rid_is_rate_limited_before_it_is_validated(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor_id, token = await _new_monitor("rid-flood@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    before = await _stored(monitor_id)
    count = await _ping_count(monitor_id)
    ingest_app.state.limiter = PingRateLimiter(per_minute=60, burst=1)

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("rate limit opened a database session")

    monkeypatch.setattr("services.ingest.main.session_factory", fail_open)
    rejected = await ingest.post(f"/ping/{token}/start", params=[("rid", "nope")])
    limited = await ingest.get(f"/ping/{token}/fail", params=[("rid", "")])
    assert rejected.status_code == 400
    assert rejected.text == "Invalid rid\n"
    assert limited.status_code == 429
    assert limited.text == "Too many pings\n"
    assert limited.headers["content-type"].startswith("text/plain")

    monkeypatch.undo()
    assert await _stored(monitor_id) == before
    assert await _ping_count(monitor_id) == count


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_unknown_token_with_a_valid_rid_is_404(
    ingest: AsyncClient,
    method: str,
) -> None:
    token = "not-a-real-ping-token-0123456789"
    response = await ingest.request(
        method,
        f"/ping/{token}",
        params={"rid": _SAMPLE_RID},
    )
    assert response.status_code == 404
    assert response.text == "Ping token not found\n"
    assert token not in response.text
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(Ping))
        assert count == 0


class _Clock:
    """Two pings land 2.0015 seconds apart, so the stored gap is 2001 ms."""

    def __init__(self) -> None:
        self._moment = datetime(2026, 3, 13, 14, 0, tzinfo=UTC)

    def now(self, tz: timezone | None = None) -> datetime:
        moment = self._moment
        self._moment = moment + timedelta(seconds=2, microseconds=1500)
        return moment


@pytest.mark.parametrize(
    ("start_method", "done_method", "path", "kind", "status"),
    [
        ("GET", "POST", "", "success", "up"),
        ("POST", "GET", "/fail", "fail", "down"),
    ],
)
async def test_get_and_post_store_an_uppercase_rid(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    start_method: str,
    done_method: str,
    path: str,
    kind: str,
    status: str,
) -> None:
    raw = "550E8400-E29B-41D4-A716-446655440000"
    rid = uuid.UUID(raw)
    monkeypatch.setattr("services.ingest.main.datetime", _Clock())
    monitor_id, token = await _new_monitor(
        f"upper-{start_method}-{done_method}-{kind}@example.com"
    )
    started = await ingest.request(
        start_method,
        f"/ping/{token}/start",
        params={"rid": raw},
    )
    finished = await ingest.request(
        done_method,
        f"/ping/{token}{path}",
        params={"rid": raw},
    )
    assert started.status_code == 200
    assert started.text == "ok\n"
    assert finished.status_code == 200
    assert finished.text == "ok\n"
    runs = await _runs(monitor_id)
    assert runs[0] == ("start", rid, None)
    assert runs[1][0] == kind
    assert runs[1][1] == rid
    assert str(runs[1][1]) == raw.lower()
    assert runs[1][2] == 2001
    stored = await _stored(monitor_id)
    assert stored["status"] == status
    if status == "down":
        assert await _open_incident_count(monitor_id) == 1


async def test_log_stores_rid_without_changing_state(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("log-rid@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    before = await _stored(monitor_id)
    events = await _event_types(monitor_id)
    assert await _open_incident_count(monitor_id) == 0
    raw = "550E8400-E29B-41D4-A716-446655440000"
    response = await ingest.post(
        f"/ping/{token}/log",
        params={"rid": raw},
        content="still running",
    )
    assert response.status_code == 200
    assert response.text == "ok\n"
    assert response.headers["content-type"].startswith("text/plain")
    assert await _stored(monitor_id) == before
    assert await _event_types(monitor_id) == events
    assert await _open_incident_count(monitor_id) == 0
    assert await _runs(monitor_id) == [
        ("success", None, None),
        ("log", uuid.UUID(raw), None),
    ]
    assert (await _bodies(monitor_id))[1] == ("log", "still running")


# A legal slug is a slug URL, including 256, nope, and -1. These are not slugs.
_BAD_EXIT_CODES = ("+1", "1.5", "00.0", "Bad", "foo.bar", "9" * 101)


async def test_exit_code_zero_marks_up_and_moves_the_deadline(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    signed = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": "exit-zero@example.com", "password": _PASSWORD},
    )
    assert signed.status_code == 201
    await confirm_signup(client, "exit-zero@example.com")
    created = await client.post("/v1/monitors", json={
        "name": "Nightly backup",
        "grace_period_seconds": 300,
        "schedule": _INTERVAL,
    })
    assert created.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    token = str(created.json()["ping_token"])

    started = await ingest.post(f"/ping/{token}/start")
    assert started.status_code == 200
    before = await _stored(monitor_id)
    assert before["status"] == "new"
    assert before["last_ping_at"] is None
    assert before["next_expected_at"] is not None
    running = await client.get(f"/v1/monitors/{monitor_id}")
    assert running.status_code == 200
    assert running.json()["running"] is True

    done = await ingest.post(f"/ping/{token}/0", content=b"cleared")
    assert done.status_code == 200
    assert done.text == "ok\n"
    assert done.headers["content-type"].startswith("text/plain")
    after = await _stored(monitor_id)
    assert after["status"] == "up"
    assert after["last_ping_at"] is not None
    assert after["next_expected_at"] is not None
    assert before["next_expected_at"] < after["next_expected_at"]
    rows = await _coded(monitor_id)
    assert [(row["kind"], row["exit_code"], row["body"]) for row in rows] == [
        ("start", None, None),
        ("success", 0, "cleared"),
    ]
    closed = await client.get(f"/v1/monitors/{monitor_id}")
    assert closed.status_code == 200
    assert closed.json()["status"] == "up"
    assert closed.json()["running"] is False


async def test_exit_code_fail_closes_the_running_label(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    signed = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": "exit-running@example.com", "password": _PASSWORD},
    )
    assert signed.status_code == 201
    await confirm_signup(client, "exit-running@example.com")
    created = await client.post("/v1/monitors", json={
        "name": "Nightly backup",
        "grace_period_seconds": 300,
        "schedule": _INTERVAL,
    })
    assert created.status_code == 201
    monitor_id = created.json()["id"]
    token = str(created.json()["ping_token"])
    assert (await ingest.post(f"/ping/{token}/start")).status_code == 200
    running = await client.get(f"/v1/monitors/{monitor_id}")
    assert running.status_code == 200
    assert running.json()["running"] is True
    failed = await ingest.post(f"/ping/{token}/1")
    assert failed.status_code == 200
    closed = await client.get(f"/v1/monitors/{monitor_id}")
    assert closed.status_code == 200
    assert closed.json()["status"] == "down"
    assert closed.json()["running"] is False


async def test_get_exit_code_stores_no_body(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("get-exit@example.com")
    response = await ingest.request("GET", f"/ping/{token}/1", content=b"ignore-me")
    assert response.status_code == 200
    assert response.text == "ok\n"
    rows = await _coded(monitor_id)
    assert [(row["kind"], row["exit_code"], row["body"]) for row in rows] == [
        ("fail", 1, None),
    ]
    assert (await _stored(monitor_id))["status"] == "down"


async def test_leading_zeros_store_the_integer_value(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("zeros@example.com")
    success = await ingest.post(f"/ping/{token}/00")
    failed = await ingest.post(f"/ping/{token}/007")
    assert success.status_code == 200
    assert failed.status_code == 200
    rows = await _coded(monitor_id)
    assert [(row["kind"], row["exit_code"]) for row in rows] == [
        ("success", 0),
        ("fail", 7),
    ]
    assert (await _stored(monitor_id))["status"] == "down"


async def test_second_exit_code_fail_keeps_the_open_incident(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("second-one@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    first = await ingest.post(f"/ping/{token}/1", content="disk full")
    assert first.status_code == 200
    assert first.text == "ok\n"
    open_ids = await _open_incident_ids(monitor_id)
    assert len(open_ids) == 1
    before = await _stored(monitor_id)
    assert before["status"] == "down"
    payloads = await _down_payloads(monitor_id)
    assert payloads == [{"from_status": "up", "body": "disk full"}]
    assert "exit_code" not in payloads[0]

    second = await ingest.post(f"/ping/{token}/1")
    assert second.status_code == 200
    assert second.text == "ok\n"
    assert await _open_incident_ids(monitor_id) == open_ids
    assert await _stored(monitor_id) == before
    assert await _down_payloads(monitor_id) == payloads
    rows = await _coded(monitor_id)
    assert [(row["kind"], row["exit_code"]) for row in rows] == [
        ("success", None),
        ("fail", 1),
        ("fail", 1),
    ]


async def test_exit_code_ping_stores_body_rid_and_duration(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = "550E8400-E29B-41D4-A716-446655440000"
    rid = uuid.UUID(raw)
    monkeypatch.setattr("services.ingest.main.datetime", _Clock())
    monitor_id, token = await _new_monitor("exit-run@example.com")
    started = await ingest.post(f"/ping/{token}/start", params={"rid": raw})
    finished = await ingest.post(
        f"/ping/{token}/1",
        params={"rid": raw},
        content="disk full",
    )
    assert started.status_code == 200
    assert finished.status_code == 200
    assert finished.text == "ok\n"
    rows = await _coded(monitor_id)
    assert rows[0]["kind"] == "start"
    assert rows[0]["rid"] == rid
    assert rows[0]["duration_ms"] is None
    assert rows[0]["exit_code"] is None
    assert rows[0]["body"] is None
    assert rows[1]["kind"] == "fail"
    assert rows[1]["rid"] == rid
    assert rows[1]["duration_ms"] == 2001
    assert rows[1]["exit_code"] == 1
    assert rows[1]["body"] == "disk full"
    assert (await _stored(monitor_id))["status"] == "down"
    payloads = await _down_payloads(monitor_id)
    assert payloads == [{"from_status": "new", "body": "disk full"}]
    assert "exit_code" not in payloads[0]
    assert "duration_ms" not in payloads[0]
    assert "rid" not in payloads[0]


async def test_plain_fail_stores_a_null_exit_code(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("plain-fail@example.com")
    response = await ingest.post(f"/ping/{token}/fail", content="disk full")
    assert response.status_code == 200
    assert response.text == "ok\n"
    rows = await _coded(monitor_id)
    assert [(row["kind"], row["exit_code"], row["body"]) for row in rows] == [
        ("fail", None, "disk full"),
    ]


async def test_named_routes_are_not_exit_codes(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("named-routes@example.com")
    assert (await ingest.get(f"/ping/{token}/start")).status_code == 200
    assert (await ingest.post(f"/ping/{token}/fail")).status_code == 200
    logged = await ingest.post(f"/ping/{token}/log", content="note")
    assert logged.status_code == 200
    missing = await ingest.get(f"/ping/{token}/log")
    assert missing.status_code == 405
    assert missing.text != "Invalid exit code\n"
    assert await _ping_count(monitor_id) == 3
    rows = await _coded(monitor_id)
    assert [(row["kind"], row["exit_code"]) for row in rows] == [
        ("start", None),
        ("fail", None),
        ("log", None),
    ]


async def test_bad_exit_code_records_nothing_and_does_not_read_the_monitor(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor_id, token = await _new_monitor("bad-code@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    assert (await ingest.post(f"/ping/{token}/start")).status_code == 200
    before = await _stored(monitor_id)
    pings = await _coded(monitor_id)
    events = await _event_types(monitor_id)
    ingest_app.state.limiter = PingRateLimiter(per_minute=60, burst=200)

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("invalid exit code opened a database session")

    monkeypatch.setattr("services.ingest.main.session_factory", fail_open)
    for code in _BAD_EXIT_CODES:
        response = await ingest.post(
            f"/ping/{token}/{code}",
            params=[("rid", "nope")],
            content=b"secret-body",
        )
        assert response.status_code == 400
        assert response.text == "Invalid exit code\n"
        assert response.headers["content-type"].startswith("text/plain")
        assert "secret-body" not in response.text
        assert token not in response.text
    for method in ("GET", "POST"):
        empty = await ingest.request(
            method,
            f"/ping/{token}/",
            params=[("rid", "nope")],
            content=b"secret-body",
        )
        assert empty.status_code == 400
        assert empty.text == "Invalid exit code\n"
        assert "secret-body" not in empty.text
    unknown = await ingest.post("/ping/not-a-real-ping-token-0123456789/+1")
    assert unknown.status_code == 400
    assert unknown.text == "Invalid exit code\n"

    monkeypatch.undo()
    assert await _stored(monitor_id) == before
    assert await _coded(monitor_id) == pings
    assert await _event_types(monitor_id) == events


async def test_invalid_exit_code_is_checked_after_the_rate_limit(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor_id, token = await _new_monitor("code-flood@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    before = await _stored(monitor_id)
    count = await _ping_count(monitor_id)
    ingest_app.state.limiter = PingRateLimiter(per_minute=60, burst=1)

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("invalid exit code opened a database session")

    monkeypatch.setattr("services.ingest.main.session_factory", fail_open)
    rejected = await ingest.post(
        f"/ping/{token}/+1",
        params=[("rid", "nope")],
        content=b"secret-body",
    )
    limited = await ingest.get(f"/ping/{token}/1", params=[("rid", "")])
    assert rejected.status_code == 400
    assert rejected.text == "Invalid exit code\n"
    assert "secret-body" not in rejected.text
    assert limited.status_code == 429
    assert limited.text == "Too many pings\n"
    assert limited.headers["content-type"].startswith("text/plain")

    monkeypatch.undo()
    assert await _stored(monitor_id) == before
    assert await _ping_count(monitor_id) == count


def _head_length(response: Any) -> int:
    """httpx drops a HEAD body. The length is the body the handler returned."""
    assert response.headers["content-type"].startswith("text/plain")
    return int(response.headers["content-length"])


_READS = (
    ("GET", ""),
    ("GET", "/start"),
    ("GET", "/fail"),
    ("GET", "/0"),
    ("GET", "/1"),
    ("HEAD", ""),
)


async def test_get_and_head_still_record_when_only_post_is_false(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("get-open@example.com", only_post=False)
    got = await ingest.get(f"/ping/{token}")
    assert got.status_code == 200
    assert got.text == "ok\n"
    head = await ingest.head(f"/ping/{token}")
    assert head.status_code == 200
    assert head.text == ""
    assert _head_length(head) == len(b"ok\n")
    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert stored["last_ping_at"] is not None
    assert await _kinds(monitor_id) == ["success", "success"]


async def test_only_post_ignores_reads_and_post_still_records(
    ingest: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rid = "550e8400-e29b-41d4-a716-446655440000"
    ingest_app.state.limiter = PingRateLimiter(per_minute=60, burst=30)
    monitor_id, token = await _new_monitor("only-post@example.com", only_post=True)
    before = await _stored(monitor_id)
    assert before["status"] == "new"
    assert before["last_ping_at"] is None
    assert before["next_expected_at"] is None
    assert await _event_types(monitor_id) == []
    assert await _open_incident_count(monitor_id) == 0

    with caplog.at_level(logging.DEBUG):
        for method, path in _READS:
            response = await ingest.request(method, f"/ping/{token}{path}", content=b"secret-body")
            assert response.status_code == 200, path
            assert token not in response.text
            assert "secret-body" not in response.text
            if method == "HEAD":
                assert response.text == ""
                assert _head_length(response) == len(b"Only POST\n")
            else:
                assert response.text == "Only POST\n"
                assert response.headers["content-type"].startswith("text/plain")
    assert "secret-body" not in caplog.text
    assert token not in _our_logs(caplog)
    assert "secret-body" not in _our_logs(caplog)
    assert await _stored(monitor_id) == before
    assert await _kinds(monitor_id) == []
    assert await _event_types(monitor_id) == []
    assert await _open_incident_count(monitor_id) == 0

    posted = await ingest.post(f"/ping/{token}")
    assert posted.status_code == 200
    assert posted.text == "ok\n"
    after_success = await _stored(monitor_id)
    assert after_success["status"] == "up"
    assert after_success["last_ping_at"] is not None
    assert after_success["next_expected_at"] is not None
    assert await _kinds(monitor_id) == ["success"]

    for method, path in (("GET", "/start"), ("GET", "/fail"), ("GET", "/0"), ("GET", "/1")):
        ignored = await ingest.request(method, f"/ping/{token}{path}")
        assert ignored.status_code == 200
        assert ignored.text == "Only POST\n"
    assert await _stored(monitor_id) == after_success
    assert await _kinds(monitor_id) == ["success"]
    assert await _event_types(monitor_id) == ["ping.received"]
    assert await _open_incident_count(monitor_id) == 0

    started = await ingest.post(f"/ping/{token}/start", params={"rid": rid}, content="boot")
    failed = await ingest.post(f"/ping/{token}/fail", content="disk full")
    logged = await ingest.post(f"/ping/{token}/log", content="note")
    coded = await ingest.post(f"/ping/{token}/1", params={"rid": rid}, content="exit one")
    for response in (started, failed, logged, coded):
        assert response.status_code == 200
        assert response.text == "ok\n"
    rows = await _coded(monitor_id)
    assert [(row["kind"], row["exit_code"], row["body"]) for row in rows] == [
        ("success", None, None),
        ("start", None, "boot"),
        ("fail", None, "disk full"),
        ("log", None, "note"),
        ("fail", 1, "exit one"),
    ]
    assert rows[1]["rid"] == uuid.UUID(rid)
    assert rows[4]["rid"] == uuid.UUID(rid)
    assert isinstance(rows[4]["duration_ms"], int)
    stored = await _stored(monitor_id)
    assert stored["status"] == "down"
    assert stored["last_ping_at"] == after_success["last_ping_at"]
    assert await _open_incident_count(monitor_id) == 1
    assert (await _event_types(monitor_id)).count("monitor.down") == 1


async def test_get_log_is_method_not_allowed_in_both_modes(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("log-method@example.com")
    assert (await ingest.post(f"/ping/{token}")).status_code == 200
    closed = await ingest.get(f"/ping/{token}/log")
    assert closed.status_code == 405
    assert closed.text != "ok\n"
    assert closed.text != "Only POST\n"
    assert await _ping_count(monitor_id) == 1

    await _set_only_post(monitor_id, True)
    still = await ingest.get(f"/ping/{token}/log")
    assert still.status_code == 405
    assert still.text != "Only POST\n"
    assert await _ping_count(monitor_id) == 1
    assert (await _stored(monitor_id))["status"] == "up"


async def test_unknown_token_get_and_head_are_404(ingest: AsyncClient) -> None:
    token = "not-a-real-ping-token-0123456789"
    got = await ingest.get(f"/ping/{token}")
    assert got.status_code == 404
    assert got.text == "Ping token not found\n"
    assert token not in got.text
    head = await ingest.head(f"/ping/{token}")
    assert head.status_code == 404
    assert head.text == ""
    assert _head_length(head) == len(b"Ping token not found\n")
    assert token not in head.text
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(Ping))
        assert count == 0


async def test_only_post_keeps_bad_rid_and_bad_exit_code(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor_id, token = await _new_monitor("only-post-bad@example.com", only_post=True)
    before = await _stored(monitor_id)
    count = await _ping_count(monitor_id)

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("rejected ping opened a database session")

    monkeypatch.setattr("services.ingest.main.session_factory", fail_open)
    for method in ("GET", "POST", "HEAD"):
        bad_rid = await ingest.request(
            method,
            f"/ping/{token}",
            params=[("rid", "nope")],
            content=b"secret-body",
        )
        assert bad_rid.status_code == 400
        if method == "HEAD":
            assert _head_length(bad_rid) == len(b"Invalid rid\n")
        else:
            assert bad_rid.text == "Invalid rid\n"
        assert "secret-body" not in bad_rid.text
        assert token not in bad_rid.text
        bad_code = await ingest.request(method, f"/ping/{token}/+1")
        assert bad_code.status_code == 400
        if method == "HEAD":
            assert _head_length(bad_code) == len(b"Invalid exit code\n")
        else:
            assert bad_code.text == "Invalid exit code\n"
        empty = await ingest.request(method, f"/ping/{token}/")
        assert empty.status_code == 400
        if method == "HEAD":
            assert _head_length(empty) == len(b"Invalid exit code\n")
        else:
            assert empty.text == "Invalid exit code\n"
    monkeypatch.undo()
    assert await _stored(monitor_id) == before
    assert await _ping_count(monitor_id) == count


async def test_ignored_read_still_consumes_the_rate_limit(ingest: AsyncClient) -> None:
    ingest_app.state.limiter = PingRateLimiter(per_minute=60, burst=2)
    monitor_id, token = await _new_monitor("only-post-limit@example.com", only_post=True)
    head = await ingest.head(f"/ping/{token}")
    got = await ingest.get(f"/ping/{token}")
    limited = await ingest.get(f"/ping/{token}")
    assert head.status_code == 200
    assert _head_length(head) == len(b"Only POST\n")
    assert got.status_code == 200
    assert got.text == "Only POST\n"
    assert limited.status_code == 429
    assert limited.text == "Too many pings\n"
    assert await _ping_count(monitor_id) == 0
    assert (await _stored(monitor_id))["status"] == "new"
    assert (await _stored(monitor_id))["last_ping_at"] is None


async def test_clearing_only_post_lets_get_record(ingest: AsyncClient) -> None:
    monitor_id, token = await _new_monitor("only-post-off@example.com", only_post=True)
    ignored = await ingest.get(f"/ping/{token}")
    assert ignored.status_code == 200
    assert ignored.text == "Only POST\n"
    assert await _kinds(monitor_id) == []
    assert (await _stored(monitor_id))["status"] == "new"

    await _set_only_post(monitor_id, False)
    recorded = await ingest.get(f"/ping/{token}")
    assert recorded.status_code == 200
    assert recorded.text == "ok\n"
    stored = await _stored(monitor_id)
    assert stored["status"] == "up"
    assert stored["last_ping_at"] is not None
    assert await _kinds(monitor_id) == ["success"]


def _slug_ping_url(ping_key: str, slug: str) -> str:
    base = settings.ping_base_url
    if base.endswith("/"):
        base = base[:-1]
    return f"{base}/{ping_key}/{slug}"


async def _rows(model: type) -> int:
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(model))
        return int(count or 0)


async def _open_account(client: AsyncClient, email: str) -> None:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    await confirm_signup(client, email)


async def _ping_key(client: AsyncClient) -> str:
    current = await client.get("/v1/workspace")
    assert current.status_code == 200
    key = current.json().get("ping_key")
    if isinstance(key, str):
        return key
    created = await client.post("/v1/workspace/ping-key")
    assert created.status_code == 201, created.text
    generated = created.json()["ping_key"]
    assert isinstance(generated, str)
    return generated


async def _open_project(client: AsyncClient, name: str = "Ops") -> dict[str, object]:
    response = await client.post("/v1/projects", json={"name": name})
    assert response.status_code == 201
    body = response.json()
    assert isinstance(body, dict)
    return body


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


async def _set_monitor_cap(value: int) -> int:
    async with session_factory() as session:
        plan = await session.scalar(select(Plan).where(Plan.is_default.is_(True)))
        assert plan is not None
        previous = plan.max_monitors
        plan.max_monitors = value
        await session.commit()
        return previous


async def test_slug_create_then_later_post_and_token_ping(
    client: AsyncClient,
    ingest: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _open_account(client, "slug-create@example.com")
    await _open_project(client, "Later")
    key = await _ping_key(client)
    projects = (await client.get("/v1/projects")).json()
    project_id = next(row["id"] for row in projects if row["name"] == "Default")
    with caplog.at_level(logging.DEBUG):
        created = await ingest.post(
            f"/ping/{key}/database-backup",
            params={"create": "1"},
            content=b"done",
        )
    assert created.status_code == 201
    assert created.text == "ok\n"
    assert created.headers["content-type"].startswith("text/plain")
    assert key not in created.text
    logged = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith(("services.", "alertify."))
    )
    assert key not in logged
    assert await _rows(Monitor) == 1
    monitor_id = uuid.UUID((await client.get("/v1/monitors")).json()[0]["id"])
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        workspace = await session.get(Workspace, monitor.workspace_id)
        assert workspace is not None
        plan = await session.get(Plan, workspace.plan_id)
        assert plan is not None
        badge = await session.scalar(select(Badge).where(Badge.monitor_id == monitor.id))
        assert badge is not None
        assert monitor.name == "database-backup"
        assert monitor.slug == "database-backup"
        assert str(monitor.project_id) == project_id
        assert monitor.status == "up"
        assert monitor.grace_period_seconds == 300
        assert monitor.interval_seconds == plan.min_interval_seconds
        assert monitor.schedule_type == "interval"
        assert list(monitor.tags) == []
        assert monitor.only_post is True
        assert monitor.description is None
        assert monitor.channels_customized is False
        assert monitor.ping_token != key
        assert badge.token != monitor.ping_token
        assert badge.token != key
        token = monitor.ping_token
    listed = (await client.get(f"/v1/monitors/{monitor_id}")).json()
    assert listed["slug_ping_url"] == _slug_ping_url(key, "database-backup")
    assert listed["status"] == "up"
    assert (await _bodies(monitor_id)) == [("success", "done")]

    again = await ingest.post(f"/ping/{key}/database-backup")
    assert again.status_code == 200
    assert again.text == "ok\n"
    with_create = await ingest.post(
        f"/ping/{key}/database-backup",
        params={"create": "1"},
    )
    assert with_create.status_code == 200
    assert with_create.text == "ok\n"
    assert await _rows(Monitor) == 1
    assert (await client.get(f"/v1/monitors/{monitor_id}")).json()["status"] == "up"

    by_token = await ingest.post(f"/ping/{token}")
    assert by_token.status_code == 200
    assert by_token.text == "ok\n"
    assert await _ping_count(monitor_id) == 4
    assert (await _stored(monitor_id))["status"] == "up"

    head = await ingest.head(f"/ping/{key}/database-backup")
    assert head.status_code == 200
    assert _head_length(head) == len(b"Only POST\n")
    assert await _ping_count(monitor_id) == 4


async def test_creating_get_or_head_records_and_a_later_read_does_not(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _open_account(client, "slug-create-read@example.com")
    key = await _ping_key(client)
    created_get = await ingest.get(f"/ping/{key}/from-get", params={"create": "1"})
    assert created_get.status_code == 201
    assert created_get.text == "ok\n"
    created_head = await ingest.head(f"/ping/{key}/from-head", params={"create": "1"})
    assert created_head.status_code == 201
    assert created_head.text == ""
    assert _head_length(created_head) == len(b"ok\n")

    listed = (await client.get("/v1/monitors")).json()
    by_slug = {row["slug"]: row for row in listed}
    assert set(by_slug) == {"from-get", "from-head"}
    for row in by_slug.values():
        assert row["only_post"] is True
        assert row["status"] == "up"
        monitor_id = uuid.UUID(str(row["id"]))
        assert await _ping_count(monitor_id) == 1
        assert (await _stored(monitor_id))["last_ping_at"] is not None

    later = await ingest.get(f"/ping/{key}/from-get")
    assert later.status_code == 200
    assert later.text == "Only POST\n"
    later_head = await ingest.head(f"/ping/{key}/from-head")
    assert later_head.status_code == 200
    assert _head_length(later_head) == len(b"Only POST\n")
    get_id = uuid.UUID(str(by_slug["from-get"]["id"]))
    head_id = uuid.UUID(str(by_slug["from-head"]["id"]))
    assert await _ping_count(get_id) == 1
    assert await _ping_count(head_id) == 1
    assert (await _stored(get_id))["status"] == "up"
    assert (await _stored(head_id))["status"] == "up"

    posted = await ingest.post(f"/ping/{key}/from-get", content=b"again")
    assert posted.status_code == 200
    assert posted.text == "ok\n"
    assert await _ping_count(get_id) == 2
    assert await _ping_count(head_id) == 1


async def test_duplicate_slug_in_another_project_records_nothing(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _open_account(client, "slug-unique@example.com")
    alpha = await _open_project(client, "Alpha")
    bravo = await _open_project(client, "Bravo")
    key = await _ping_key(client)
    left = await _open_monitor(
        client,
        name="Alpha job",
        project_id=alpha["id"],
        slug="database-backup",
    )
    taken = await client.post(
        "/v1/monitors",
        json={
            "name": "Bravo job",
            "grace_period_seconds": 300,
            "schedule": _INTERVAL,
            "project_id": bravo["id"],
            "slug": "database-backup",
        },
    )
    assert taken.status_code == 409
    assert taken.json() == {"detail": "Slug already exists"}
    assert await _rows(Monitor) == 1
    assert await _rows(Ping) == 0

    legacy = await ingest.post(f"/ping/{key}/database-backup", content=b"secret-body")
    root = await ingest.post(f"/{key}/database-backup", content=b"again")
    assert legacy.status_code == 200
    assert legacy.text == "ok\n"
    assert root.status_code == 200
    assert root.text == "ok\n"
    assert key not in legacy.text
    assert key not in root.text
    assert await _rows(Monitor) == 1
    assert await _ping_count(uuid.UUID(str(left["id"]))) == 2
    assert (await client.get(f"/v1/monitors/{left['id']}")).json()["status"] == "up"
    health = await ingest.get("/health")
    assert health.status_code == 200


async def test_slug_create_at_monitor_cap_records_nothing(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _open_account(client, "slug-cap@example.com")
    project = await _open_project(client)
    key = await _ping_key(client)
    await _open_monitor(client, name="Already here", project_id=project["id"])
    assert await _rows(Monitor) == 1
    assert await _rows(Ping) == 0
    previous = await _set_monitor_cap(1)
    try:
        rejected = await ingest.post(
            f"/ping/{key}/database-backup",
            params={"create": "1"},
            content=b"secret-body",
        )
    finally:
        await _set_monitor_cap(previous)
    assert rejected.status_code == 400
    assert rejected.text == "Plan monitor limit is 1.\n"
    assert rejected.headers["content-type"].startswith("text/plain")
    assert "secret-body" not in rejected.text
    assert key not in rejected.text
    assert await _rows(Monitor) == 1
    assert await _rows(Ping) == 0
    listed = (await client.get("/v1/monitors")).json()
    assert [row["name"] for row in listed] == ["Already here"]
    assert listed[0]["slug"] is None


async def test_slug_only_post_ignores_reads(client: AsyncClient, ingest: AsyncClient) -> None:
    await _open_account(client, "slug-only-post@example.com")
    project = await _open_project(client)
    key = await _ping_key(client)
    monitor = await _open_monitor(
        client,
        project_id=project["id"],
        slug="database-backup",
        only_post=True,
    )
    monitor_id = uuid.UUID(str(monitor["id"]))
    for method, path in (
        ("GET", ""),
        ("HEAD", ""),
        ("GET", "/start"),
        ("HEAD", "/fail"),
        ("GET", "/0"),
        ("HEAD", "/1"),
    ):
        response = await ingest.request(method, f"/ping/{key}/database-backup{path}")
        assert response.status_code == 200
        if method == "HEAD":
            assert _head_length(response) == len(b"Only POST\n")
        else:
            assert response.text == "Only POST\n"
    missing = await ingest.get(f"/ping/{key}/database-backup/log")
    head_log = await ingest.head(f"/ping/{key}/database-backup/log")
    assert missing.status_code == 405
    assert head_log.status_code == 405
    assert await _ping_count(monitor_id) == 0
    assert (await _stored(monitor_id))["status"] == "new"
    assert (await _stored(monitor_id))["last_ping_at"] is None

    recorded = await ingest.post(f"/ping/{key}/database-backup", content=b"posted")
    assert recorded.status_code == 200
    assert recorded.text == "ok\n"
    assert await _kinds(monitor_id) == ["success"]
    assert (await _bodies(monitor_id)) == [("success", "posted")]
    assert (await _stored(monitor_id))["status"] == "up"


async def test_slug_bad_rid_does_not_look_up(
    client: AsyncClient,
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _open_account(client, "slug-rid@example.com")
    project = await _open_project(client)
    key = await _ping_key(client)
    ingest_app.state.limiter = PingRateLimiter(per_minute=60, burst=200)

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("bad rid opened a database session")

    monkeypatch.setattr("services.ingest.main.session_factory", fail_open)
    for method, path in (
        ("GET", ""),
        ("POST", ""),
        ("HEAD", "/start"),
        ("POST", "/fail"),
        ("POST", "/log"),
        ("GET", "/0"),
        ("POST", "/1"),
    ):
        response = await ingest.request(
            method,
            f"/ping/{key}/database-backup{path}",
            params=[("rid", "nope")],
            content=b"secret-body",
        )
        assert response.status_code == 400, path
        if method == "HEAD":
            assert _head_length(response) == len(b"Invalid rid\n")
        else:
            assert response.text == "Invalid rid\n"
        assert "secret-body" not in response.text
        assert key not in response.text
    illegal = await ingest.post(
        f"/ping/{key}/Not-Legal",
        params=[("rid", "nope")],
        content=b"secret-body",
    )
    assert illegal.status_code == 400
    assert illegal.text == "Invalid exit code\n"
    bad_code = await ingest.post(
        f"/ping/{key}/database-backup/nope",
        params=[("rid", "nope")],
        content=b"secret-body",
    )
    assert bad_code.status_code == 400
    assert bad_code.text == "Invalid exit code\n"
    assert key not in bad_code.text

    ingest_app.state.limiter = PingRateLimiter(per_minute=60, burst=1)
    first = await ingest.post(f"/ping/{key}/database-backup", params=[("rid", "nope")])
    second = await ingest.get(f"/ping/{key}/database-backup/start", params=[("rid", "")])
    assert first.status_code == 400
    assert first.text == "Invalid rid\n"
    assert second.status_code == 429
    assert second.text == "Too many pings\n"


async def test_slug_start_fail_log_and_exit_code(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _open_account(client, "slug-routes@example.com")
    project = await _open_project(client)
    key = await _ping_key(client)
    monitor = await _open_monitor(client, project_id=project["id"], slug="database-backup")
    monitor_id = uuid.UUID(str(monitor["id"]))
    url = f"/ping/{key}/database-backup"
    raw = "550E8400-E29B-41D4-A716-446655440000"
    rid = uuid.UUID(raw)

    started = await ingest.post(f"{url}/start", params={"rid": raw})
    assert started.status_code == 200
    assert started.text == "ok\n"
    assert (await _stored(monitor_id))["status"] == "new"
    logged = await ingest.post(f"{url}/log", content=b"still going")
    assert logged.status_code == 200
    missing = await ingest.get(f"{url}/log")
    head_log = await ingest.head(f"{url}/log")
    assert missing.status_code == 405
    assert missing.text != "Invalid exit code\n"
    assert head_log.status_code == 405
    coded = await ingest.post(f"{url}/0", params={"rid": raw}, content=b"cleared")
    assert coded.status_code == 200
    failed = await ingest.post(f"{url}/fail", content=b"disk full")
    assert failed.status_code == 200
    exit_fail = await ingest.post(f"{url}/2", content=b"y" * (settings.ping_body_limit_bytes + 30))
    assert exit_fail.status_code == 200
    rows = await _coded(monitor_id)
    assert [(row["kind"], row["exit_code"]) for row in rows] == [
        ("start", None),
        ("log", None),
        ("success", 0),
        ("fail", None),
        ("fail", 2),
    ]
    assert rows[0]["rid"] == rid
    assert rows[1]["body"] == "still going"
    assert rows[1]["rid"] is None
    assert rows[2]["rid"] == rid
    assert rows[2]["body"] == "cleared"
    assert rows[3]["exit_code"] is None
    assert rows[3]["body"] == "disk full"
    assert rows[4]["body"] == "y" * settings.ping_body_limit_bytes
    assert (await _stored(monitor_id))["status"] == "down"
    assert await _ping_count(monitor_id) == 5

    absent = await ingest.post(f"/ping/{key}/missing-job")
    repeated = await ingest.post(
        f"/ping/{key}/missing-job",
        params=[("create", "1"), ("create", "1")],
    )
    other = await ingest.post(f"/ping/{key}/missing-job", params={"create": "true"})
    assert absent.status_code == 404
    assert absent.text == "Slug not found\n"
    assert repeated.status_code == 404
    assert repeated.text == "Slug not found\n"
    assert other.status_code == 404
    assert other.text == "Slug not found\n"
    unknown_key = "not-a-real-ping-key-0123456789abcdef"
    unknown = await ingest.post(f"/ping/{unknown_key}/database-backup")
    assert unknown.status_code == 404
    assert unknown.text == "Ping key not found\n"
    assert unknown_key not in unknown.text
    assert await _rows(Monitor) == 1


async def test_numeric_slug_is_success_and_token_exit_code_still_wins(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _open_account(client, "slug-zero@example.com")
    project = await _open_project(client)
    key = await _ping_key(client)
    monitor = await _open_monitor(client, name="Zero", project_id=project["id"], slug="0")
    monitor_id = uuid.UUID(str(monitor["id"]))
    token = str(monitor["ping_token"])

    slug_zero = await ingest.post(f"/ping/{key}/0", content=b"slug-success")
    assert slug_zero.status_code == 200
    assert slug_zero.text == "ok\n"
    token_zero = await ingest.post(f"/ping/{token}/0", content=b"exit-zero")
    assert token_zero.status_code == 200
    slug_fail = await ingest.post(f"/ping/{key}/0/1", content=b"exit-one")
    assert slug_fail.status_code == 200
    rows = await _coded(monitor_id)
    assert [(row["kind"], row["exit_code"], row["body"]) for row in rows] == [
        ("success", None, "slug-success"),
        ("success", 0, "exit-zero"),
        ("fail", 1, "exit-one"),
    ]
    assert (await _stored(monitor_id))["status"] == "down"


async def test_unknown_token_url_is_unchanged(ingest: AsyncClient) -> None:
    token = "not-a-real-ping-token-0123456789"
    plain = await ingest.post(f"/ping/{token}")
    start = await ingest.get(f"/ping/{token}/start")
    code = await ingest.post(f"/ping/{token}/0")
    assert plain.status_code == 404
    assert plain.text == "Ping token not found\n"
    assert start.status_code == 404
    assert start.text == "Ping token not found\n"
    assert code.status_code == 404
    assert code.text == "Ping token not found\n"
    assert token not in plain.text
    assert token not in code.text
    slug = await ingest.post(f"/ping/{token}/database-backup")
    hyphen = await ingest.post(f"/ping/{token}/-1")
    assert slug.status_code == 404
    assert slug.text == "Ping key not found\n"
    assert hyphen.status_code == 404
    assert hyphen.text == "Ping key not found\n"
    assert token not in slug.text
    assert await _rows(Ping) == 0
    assert await _rows(Monitor) == 0


async def test_root_paths_match_the_legacy_ping_prefix(
    client: AsyncClient,
    ingest: AsyncClient,
) -> None:
    await _open_account(client, "root-ping@example.com")
    project = await _open_project(client)
    key = await _ping_key(client)
    monitor = await _open_monitor(
        client,
        name="Root",
        project_id=project["id"],
        slug="nightly",
    )
    monitor_id = uuid.UUID(str(monitor["id"]))
    token = str(monitor["ping_token"])

    health = await ingest.get("/health")
    assert health.status_code == 200
    assert health.text == "ok\n"

    success = await ingest.post(f"/{token}", content=b"root-ok")
    legacy = await ingest.post(f"/ping/{token}", content=b"legacy-ok")
    started = await ingest.post(f"/{token}/start")
    failed = await ingest.post(f"/{token}/fail", content=b"root-fail")
    logged = await ingest.post(f"/{token}/log", content=b"root-log")
    coded = await ingest.post(f"/{token}/2", content=b"root-code")
    slug = await ingest.post(f"/{key}/nightly", content=b"root-slug")
    slug_legacy = await ingest.post(f"/ping/{key}/nightly", content=b"legacy-slug")
    assert {success.status_code, legacy.status_code, started.status_code, failed.status_code, logged.status_code, coded.status_code, slug.status_code, slug_legacy.status_code} == {200}
    assert success.text == "ok\n"
    assert slug.text == "ok\n"
    kinds = await _kinds(monitor_id)
    assert kinds == ["success", "success", "start", "fail", "log", "fail", "success", "success"]
    assert await ingest.get("/health")
    assert (await ingest.get("/health")).text == "ok\n"


async def test_process_cap_returns_429_before_a_database_session(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ingest_app.state.process_limiter = PingRateLimiter(per_minute=2000, burst=0)

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("process cap opened a database session")

    monkeypatch.setattr("services.ingest.main.session_factory", fail_open)
    response = await ingest.post("/ping/not-looked-up")
    assert response.status_code == 429
    assert response.text == "Too many pings\n"
    assert int(response.headers["retry-after"]) >= 1


async def test_ip_cap_returns_429_before_a_database_session(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ingest_app.state.ip_limiter = PingRateLimiter(per_minute=300, burst=0)

    def fail_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("ip cap opened a database session")

    monkeypatch.setattr("services.ingest.main.session_factory", fail_open)
    response = await ingest.post(
        "/ping/not-looked-up",
        headers={"X-Real-IP": "203.0.113.8"},
    )
    assert response.status_code == 429
    assert response.text == "Too many pings\n"
    assert int(response.headers["retry-after"]) >= 1


async def test_a_full_secret_map_refuses_a_new_token_and_serves_a_tracked_one(
    ingest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _monitor_id, token = await _new_monitor("full-map@example.com")
    limiter = PingRateLimiter(max_keys=1, burst=5)
    assert limiter.allow(token) is True
    ingest_app.state.limiter = limiter
    opened = {"count": 0}
    real_factory = session_factory

    def counting() -> object:
        opened["count"] += 1
        return real_factory()

    monkeypatch.setattr("services.ingest.main.session_factory", counting)
    refused = await ingest.post("/ping/brand-new-token-not-tracked-0123456789")
    assert refused.status_code == 429
    assert refused.text == "Too many pings\n"
    assert int(refused.headers["retry-after"]) >= 1
    assert opened["count"] == 0
    served = await ingest.post(f"/ping/{token}")
    assert served.status_code == 200
    assert served.text == "ok\n"
    assert opened["count"] == 1
