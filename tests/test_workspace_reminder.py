"""Workspace down reminder setting and the worker's hourly or daily email."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from alertify.auth.service import signup
from alertify.config import settings
from alertify.db.models.delivery import Channel, Event, Notification
from alertify.db.models.enums import MemberRole
from alertify.db.models.identity import User, Workspace, WorkspaceMember
from alertify.db.models.monitoring import Incident, Monitor
from alertify.db.session import session_factory
from alertify.monitors import create_monitor
from alertify.projects import create_project
from alertify.reminders.format import render_reminder
from services.worker.main import run_once, run_reminder_pass
from tests.conftest import _open_client, confirm_signup

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
def _subject(count: int) -> str:
    if count == 1:
        return "Still down: 1 monitor"
    return f"Still down: {count} monitors"


_EXAMPLE = (
    "Still down: 2 monitors\n"
    "\n"
    "Nightly backup \u2014 Client work \u2014 2h 5m\n"
    "Heartbeat \u2014 Ungrouped \u2014 10m 0s\n"
)


class Recorder:
    def __init__(self, error: BaseException | None = None) -> None:
        self.messages: list[dict[str, object]] = []
        self.error = error

    async def send_mail(self, **kwargs: object) -> None:
        if self.error is not None and not self.messages:
            self.messages.append(kwargs)
            raise self.error
        self.messages.append(kwargs)


class Slow:
    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.entered = asyncio.Event()
        self.calls: list[str] = []

    async def send_mail(self, **kwargs: object) -> None:
        self.calls.append(str(kwargs["recipient"]))
        self.entered.set()
        await self.release.wait()


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", 2525)
    monkeypatch.setattr(settings, "smtp_username", "report-user")
    monkeypatch.setattr(settings, "smtp_password", "super-secret-password")
    monkeypatch.setattr(settings, "smtp_from", "reports@example.com")
    monkeypatch.setattr(settings, "smtp_starttls", False)


def _line(name: str, project: str, duration: str) -> str:
    return f"{name} \u2014 {project} \u2014 {duration}"


def _body(lines: list[str]) -> str:
    return _subject(len(lines)) + "\n\n" + "\n".join(lines) + "\n"


async def _signup_client(
    client: AsyncClient,
    *,
    name: str = "Ada",
    email: str = "ada@example.com",
) -> dict[str, object]:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": name, "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    return await confirm_signup(client, email)


async def _state(workspace_id: uuid.UUID) -> dict[str, object]:
    async with session_factory() as session:
        workspace = await session.get(Workspace, workspace_id)
        assert workspace is not None
        return {
            "name": workspace.name,
            "report": workspace.report,
            "report_enabled_at": workspace.report_enabled_at,
            "report_sent_period": workspace.report_sent_period,
            "reminder": workspace.reminder,
            "reminder_enabled_at": workspace.reminder_enabled_at,
            "reminder_sent_at": workspace.reminder_sent_at,
        }


async def _set_reminder(
    workspace_id: uuid.UUID,
    reminder: str,
    enabled_at: datetime | None,
    sent_at: datetime | None,
) -> None:
    async with session_factory() as session:
        workspace = await session.get(Workspace, workspace_id)
        assert workspace is not None
        workspace.reminder = reminder
        workspace.reminder_enabled_at = enabled_at
        workspace.reminder_sent_at = sent_at
        await session.commit()


async def _set_report(
    workspace_id: uuid.UUID,
    report: str,
    enabled_at: datetime | None,
    sent_period: str | None,
) -> None:
    async with session_factory() as session:
        workspace = await session.get(Workspace, workspace_id)
        assert workspace is not None
        workspace.report = report
        workspace.report_enabled_at = enabled_at
        workspace.report_sent_period = sent_period
        await session.commit()


async def _count(model: type) -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def _add_monitor(
    session,
    workspace_id: uuid.UUID,
    name: str,
    *,
    project_id: uuid.UUID | None,
    status: str,
    now: datetime,
) -> Monitor:
    monitor = await create_monitor(
        session,
        workspace_id,
        name=name,
        grace_period_seconds=300,
        project_id=project_id,
        tags=[],
        schedule=_INTERVAL,
        now=now,
    )
    monitor.status = status
    return monitor


def _incident(
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    started_at: datetime,
    resolved_at: datetime | None,
) -> Incident:
    return Incident(
        workspace_id=workspace_id,
        monitor_id=monitor_id,
        started_at=started_at,
        resolved_at=resolved_at,
    )


def _enable(
    workspace,
    reminder: str,
    enabled_at: datetime,
    sent_at: datetime | None = None,
) -> None:
    workspace.reminder = reminder
    workspace.reminder_enabled_at = enabled_at
    workspace.reminder_sent_at = sent_at


def test_reminder_text() -> None:
    subject, body = render_reminder(
        [
            ("Nightly backup", "Client work", 7500),
            ("Heartbeat", "Ungrouped", 600),
        ]
    )
    assert subject == _subject(2)
    assert body == _EXAMPLE
    one_subject, one_body = render_reminder([("Heartbeat", "Ungrouped", 3600)])
    assert one_subject == "Still down: 1 monitor"
    assert one_body == "Still down: 1 monitor\n\nHeartbeat \u2014 Ungrouped \u2014 1h\n"
    assert subject == body.splitlines()[0]
    assert body.endswith("\n")
    assert not body.endswith("\n\n")


async def test_get_and_patch_reminder(client: AsyncClient) -> None:
    created = await _signup_client(client)
    workspace_id = uuid.UUID(str(created["workspace"]["id"]))
    shape = {
        "id": str(workspace_id),
        "name": "Ada's workspace",
        "report": "off",
        "reminder": "off",
        "ping_key": None,
    }

    fetched = await client.get("/v1/workspace")
    assert fetched.status_code == 200
    assert fetched.json() == shape
    assert (await _state(workspace_id))["reminder_enabled_at"] is None
    assert (await _state(workspace_id))["reminder_sent_at"] is None

    same_off = await client.patch("/v1/workspace", json={"reminder": "off"})
    assert same_off.status_code == 200
    assert same_off.json()["reminder"] == "off"
    assert (await _state(workspace_id))["reminder_enabled_at"] is None

    before = datetime.now(UTC)
    hourly = await client.patch("/v1/workspace", json={"reminder": "hourly"})
    after = datetime.now(UTC)
    assert hourly.status_code == 200
    assert set(hourly.json()) == {"id", "name", "report", "reminder", "ping_key"}
    assert hourly.json() == shape | {"reminder": "hourly"}
    enabled_at = (await _state(workspace_id))["reminder_enabled_at"]
    assert isinstance(enabled_at, datetime)
    assert before <= enabled_at <= after
    stored = await _state(workspace_id)
    assert stored["reminder_sent_at"] is None
    assert stored["report"] == "off"
    assert stored["report_enabled_at"] is None
    assert stored["report_sent_period"] is None

    sentinel_enabled = datetime(2020, 1, 1, tzinfo=UTC)
    sentinel_sent = datetime(2020, 6, 1, tzinfo=UTC)
    await _set_reminder(workspace_id, "hourly", sentinel_enabled, sentinel_sent)
    again = await client.patch("/v1/workspace", json={"reminder": "hourly"})
    assert again.status_code == 200
    assert again.json()["reminder"] == "hourly"
    stored = await _state(workspace_id)
    assert stored["reminder_enabled_at"] == sentinel_enabled
    assert stored["reminder_sent_at"] == sentinel_sent
    assert stored["report"] == "off"

    before = datetime.now(UTC)
    daily = await client.patch("/v1/workspace", json={"reminder": "daily"})
    after = datetime.now(UTC)
    assert daily.status_code == 200
    assert daily.json()["reminder"] == "daily"
    stored = await _state(workspace_id)
    moved = stored["reminder_enabled_at"]
    assert isinstance(moved, datetime)
    assert before <= moved <= after
    assert stored["reminder_sent_at"] == sentinel_sent
    assert stored["report"] == "off"
    assert stored["report_enabled_at"] is None

    turned_off = await client.patch("/v1/workspace", json={"reminder": "off"})
    assert turned_off.status_code == 200
    assert turned_off.json()["reminder"] == "off"
    stored = await _state(workspace_id)
    assert stored["reminder_enabled_at"] == moved
    assert stored["reminder_sent_at"] == sentinel_sent

    before = datetime.now(UTC)
    weekly = await client.patch("/v1/workspace", json={"report": "weekly"})
    after = datetime.now(UTC)
    assert weekly.status_code == 200
    assert weekly.json()["report"] == "weekly"
    assert weekly.json()["reminder"] == "off"
    stored = await _state(workspace_id)
    assert stored["reminder"] == "off"
    assert stored["reminder_enabled_at"] == moved
    assert stored["reminder_sent_at"] == sentinel_sent
    report_enabled = stored["report_enabled_at"]
    assert isinstance(report_enabled, datetime)
    assert before <= report_enabled <= after
    assert stored["report_sent_period"] is None

    report_sentinel = datetime(2021, 1, 4, tzinfo=UTC)
    await _set_report(workspace_id, "weekly", report_sentinel, "weekly:2020-W01")
    before = datetime.now(UTC)
    only_reminder = await client.patch("/v1/workspace", json={"reminder": "hourly"})
    after = datetime.now(UTC)
    assert only_reminder.status_code == 200
    assert only_reminder.json()["report"] == "weekly"
    assert only_reminder.json()["reminder"] == "hourly"
    stored = await _state(workspace_id)
    assert stored["report"] == "weekly"
    assert stored["report_enabled_at"] == report_sentinel
    assert stored["report_sent_period"] == "weekly:2020-W01"
    hourly_enabled = stored["reminder_enabled_at"]
    assert isinstance(hourly_enabled, datetime)
    assert before <= hourly_enabled <= after
    assert stored["reminder_sent_at"] == sentinel_sent

    before = datetime.now(UTC)
    only_report = await client.patch("/v1/workspace", json={"report": "monthly"})
    after = datetime.now(UTC)
    assert only_report.status_code == 200
    assert only_report.json()["reminder"] == "hourly"
    stored = await _state(workspace_id)
    assert stored["reminder"] == "hourly"
    assert stored["reminder_enabled_at"] == hourly_enabled
    assert stored["reminder_sent_at"] == sentinel_sent
    assert stored["report"] == "monthly"
    monthly_enabled = stored["report_enabled_at"]
    assert isinstance(monthly_enabled, datetime)
    assert before <= monthly_enabled <= after
    assert stored["report_sent_period"] == "weekly:2020-W01"

    before = datetime.now(UTC)
    both = await client.patch(
        "/v1/workspace",
        json={"report": "weekly", "reminder": "daily"},
    )
    after = datetime.now(UTC)
    assert both.status_code == 200
    assert both.json()["report"] == "weekly"
    assert both.json()["reminder"] == "daily"
    stored = await _state(workspace_id)
    assert stored["report_sent_period"] == "weekly:2020-W01"
    assert stored["reminder_sent_at"] == sentinel_sent
    assert stored["report_enabled_at"] == stored["reminder_enabled_at"]
    assert isinstance(stored["report_enabled_at"], datetime)
    assert before <= stored["report_enabled_at"] <= after
    kept = await _state(workspace_id)

    async with session_factory() as session:
        membership = await session.scalar(
            select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id)
        )
        assert membership is not None
        membership.role = MemberRole.MEMBER.value
        await session.commit()

    denied = await client.patch("/v1/workspace", json={"reminder": "hourly"})
    assert denied.status_code == 403
    assert denied.json() == {"detail": "Only an owner can change the workspace."}
    denied_both = await client.patch(
        "/v1/workspace",
        json={"report": "monthly", "reminder": "off"},
    )
    assert denied_both.status_code == 403
    assert await _state(workspace_id) == kept
    still = await client.get("/v1/workspace")
    assert still.status_code == 200
    assert still.json()["reminder"] == "daily"
    assert still.json()["report"] == "weekly"

    for payload in (
        {"reminder": "weekly"},
        {"reminder": "Hourly"},
        {"reminder": None},
        {"report": None},
        {},
        {"reminder": 1},
    ):
        rejected = await client.patch("/v1/workspace", json=payload)
        assert rejected.status_code == 422
    assert await _state(workspace_id) == kept


async def test_reminder_column_rejects_other_values_and_defaults_off() -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "legacy@example.com", _PASSWORD)
        legacy_id = uuid.uuid4()
        await session.execute(
            text(
                "INSERT INTO workspaces (id, plan_id, name) "
                "VALUES (:id, :plan, 'Legacy')"
            ),
            {"id": legacy_id, "plan": created.workspace.plan_id},
        )
        await session.commit()
    stored = await _state(legacy_id)
    assert stored["reminder"] == "off"
    assert stored["reminder_enabled_at"] is None
    assert stored["reminder_sent_at"] is None
    assert stored["report"] == "off"
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                text("UPDATE workspaces SET reminder = 'weekly' WHERE id = :id"),
                {"id": legacy_id},
            )
            await session.commit()


async def test_hourly_waits_until_the_outage_is_an_hour_old(smtp: None) -> None:
    started = datetime(2026, 6, 2, 10, tzinfo=UTC)
    async with session_factory() as session:
        created = await signup(session, "Ada", "ada-hourly@example.com", _PASSWORD)
        workspace_id = created.workspace.id
        winner = User(email="winner@example.com", name="Winner", password_hash=None)
        same_time = User(email="same-time@example.com", name="Same", password_hash=None)
        early_member = User(email="early-member@example.com", name="Member", password_hash=None)
        session.add_all([winner, same_time, early_member])
        await session.flush()
        when = datetime(2020, 1, 1, tzinfo=UTC)
        session.add_all(
            [
                WorkspaceMember(
                    id=uuid.UUID("00000000-0000-4000-8000-000000000001"),
                    workspace_id=workspace_id,
                    user_id=winner.id,
                    role=MemberRole.OWNER.value,
                    created_at=when,
                ),
                WorkspaceMember(
                    id=uuid.UUID("00000000-0000-4000-8000-0000000000ff"),
                    workspace_id=workspace_id,
                    user_id=same_time.id,
                    role=MemberRole.OWNER.value,
                    created_at=when,
                ),
                WorkspaceMember(
                    workspace_id=workspace_id,
                    user_id=early_member.id,
                    role=MemberRole.MEMBER.value,
                    created_at=datetime(2019, 1, 1, tzinfo=UTC),
                ),
            ]
        )
        project = await create_project(session, workspace_id, "Client work")
        monitor = await _add_monitor(
            session,
            workspace_id,
            "Heartbeat",
            project_id=project.id,
            status="down",
            now=started,
        )
        session.add(_incident(workspace_id, monitor.id, started, None))
        _enable(created.workspace, "hourly", started - timedelta(days=1))
        monitor_id = monitor.id
        await session.commit()

    transport = Recorder()
    assert await run_reminder_pass(started, transport=transport) == 0
    assert transport.messages == []
    assert (await _state(workspace_id))["reminder_sent_at"] is None

    due = started + timedelta(hours=1)
    assert await run_reminder_pass(due, transport=transport) == 1
    assert len(transport.messages) == 1
    message = transport.messages[0]
    assert message["recipient"] == "winner@example.com"
    assert message["subject"] == _subject(1)
    assert message["body"] == _body([_line("Heartbeat", "Client work", "1h")])
    assert message["subject"] == str(message["body"]).splitlines()[0]
    assert message["host"] == "smtp.example.com"
    assert message["port"] == 2525
    assert message["username"] == "report-user"
    assert message["password"] == "super-secret-password"
    assert message["sender"] == "reports@example.com"
    assert message["starttls"] is False
    assert (await _state(workspace_id))["reminder_sent_at"] == due
    assert await _count(Event) == 0
    assert await _count(Notification) == 0
    assert await _count(Channel) == 1

    assert await run_reminder_pass(due + timedelta(minutes=30), transport=transport) == 0
    assert len(transport.messages) == 1
    assert (await _state(workspace_id))["reminder_sent_at"] == due

    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        monitor.status = "up"
        incident = await session.scalar(
            select(Incident).where(
                Incident.monitor_id == monitor_id,
                Incident.resolved_at.is_(None),
            )
        )
        assert incident is not None
        incident.resolved_at = due + timedelta(hours=1)
        await session.commit()

    assert await run_reminder_pass(due + timedelta(hours=2), transport=transport) == 0
    assert len(transport.messages) == 1
    assert (await _state(workspace_id))["reminder_sent_at"] == due


async def test_enabling_while_already_down_waits_one_hour(smtp: None) -> None:
    enabled = datetime(2026, 4, 1, 12, tzinfo=UTC)
    started = enabled - timedelta(hours=5)
    async with session_factory() as session:
        created = await signup(session, "Ada", "already@example.com", _PASSWORD)
        monitor = await _add_monitor(
            session,
            created.workspace.id,
            "Heartbeat",
            project_id=None,
            status="down",
            now=enabled,
        )
        session.add(_incident(created.workspace.id, monitor.id, started, None))
        _enable(created.workspace, "hourly", enabled)
        workspace_id = created.workspace.id
        await session.commit()

    transport = Recorder()
    assert await run_reminder_pass(enabled, transport=transport) == 0
    assert await run_reminder_pass(enabled + timedelta(hours=1) - timedelta(seconds=1), transport=transport) == 0
    assert transport.messages == []
    assert (await _state(workspace_id))["reminder_sent_at"] is None

    due = enabled + timedelta(hours=1)
    assert await run_reminder_pass(due, transport=transport) == 1
    assert transport.messages[0]["body"] == _body([_line("Heartbeat", "Ungrouped", "6h")])
    assert (await _state(workspace_id))["reminder_sent_at"] == due


async def test_two_down_monitors_list_the_longer_one_first(smtp: None) -> None:
    started = datetime(2026, 6, 1, 12, tzinfo=UTC)
    send_at = started + timedelta(seconds=7500)
    async with session_factory() as session:
        created = await signup(session, "Ada", "two@example.com", _PASSWORD)
        workspace_id = created.workspace.id
        project = await create_project(session, workspace_id, "Client work")
        nightly = await _add_monitor(
            session,
            workspace_id,
            "Nightly backup",
            project_id=project.id,
            status="down",
            now=started,
        )
        closed = await _add_monitor(
            session,
            workspace_id,
            "Closed",
            project_id=None,
            status="down",
            now=started,
        )
        awake = await _add_monitor(
            session,
            workspace_id,
            "Awake",
            project_id=project.id,
            status="up",
            now=started,
        )
        session.add(_incident(workspace_id, nightly.id, started, None))
        session.add(
            _incident(
                workspace_id,
                closed.id,
                started - timedelta(days=2),
                started - timedelta(days=1),
            )
        )
        session.add(_incident(workspace_id, awake.id, send_at - timedelta(minutes=5), None))
        _enable(created.workspace, "hourly", started - timedelta(days=1))
        nightly_id = nightly.id
        await session.commit()

    transport = Recorder()
    early = started + timedelta(hours=1) - timedelta(seconds=1)
    assert await run_reminder_pass(early, transport=transport) == 0
    assert transport.messages == []
    assert (await _state(workspace_id))["reminder_sent_at"] is None

    async with session_factory() as session:
        heartbeat = await _add_monitor(
            session,
            workspace_id,
            "Heartbeat",
            project_id=None,
            status="down",
            now=send_at,
        )
        await _add_monitor(
            session,
            workspace_id,
            "Silent",
            project_id=None,
            status="down",
            now=send_at,
        )
        session.add(
            _incident(
                workspace_id,
                heartbeat.id,
                send_at - timedelta(seconds=600, milliseconds=900),
                None,
            )
        )
        await session.commit()

    assert await run_reminder_pass(send_at, transport=transport) == 1
    assert transport.messages[0]["subject"] == _subject(2)
    assert transport.messages[0]["body"] == _EXAMPLE
    assert "Still down: 2 monitors" in str(transport.messages[0]["html"])
    assert "Nightly backup" in str(transport.messages[0]["html"])
    assert "Silent" not in str(transport.messages[0]["body"])
    assert "Closed" not in str(transport.messages[0]["body"])
    assert "Awake" not in str(transport.messages[0]["body"])
    assert (await _state(workspace_id))["reminder_sent_at"] == send_at

    assert await run_reminder_pass(send_at + timedelta(minutes=59), transport=transport) == 0
    assert len(transport.messages) == 1

    async with session_factory() as session:
        nightly = await session.get(Monitor, nightly_id)
        assert nightly is not None
        nightly.status = "up"
        incident = await session.scalar(
            select(Incident).where(
                Incident.monitor_id == nightly_id,
                Incident.resolved_at.is_(None),
            )
        )
        assert incident is not None
        incident.resolved_at = send_at + timedelta(minutes=30)
        await session.commit()

    later = send_at + timedelta(hours=1)
    assert await run_reminder_pass(later, transport=transport) == 1
    assert transport.messages[1]["body"] == _body([_line("Heartbeat", "Ungrouped", "1h 10m")])
    assert "Nightly backup" not in str(transport.messages[1]["body"])
    assert (await _state(workspace_id))["reminder_sent_at"] == later
    assert await _count(Event) == 0
    assert await _count(Notification) == 0


async def test_equal_durations_order_by_name_then_id(smtp: None) -> None:
    moment = datetime(2026, 8, 1, 12, tzinfo=UTC)
    started = moment - timedelta(hours=1)
    async with session_factory() as session:
        created = await signup(session, "Ada", "order@example.com", _PASSWORD)
        workspace_id = created.workspace.id
        alpha_project = await create_project(session, workspace_id, "Alpha")
        zebra = await create_project(session, workspace_id, "Zebra")
        first = await _add_monitor(
            session, workspace_id, "Alpha", project_id=alpha_project.id, status="down", now=moment
        )
        second = await _add_monitor(
            session, workspace_id, "Alpha", project_id=zebra.id, status="down", now=moment
        )
        bravo = await _add_monitor(
            session, workspace_id, "Bravo", project_id=None, status="down", now=moment
        )
        smaller, larger = sorted((first, second), key=lambda monitor: monitor.id)
        smaller.project_id = zebra.id
        larger.project_id = alpha_project.id
        session.add_all(
            [
                _incident(workspace_id, smaller.id, started, None),
                _incident(workspace_id, larger.id, started, None),
                _incident(workspace_id, bravo.id, started, None),
            ]
        )
        _enable(created.workspace, "hourly", started - timedelta(days=1))
        await session.commit()

    transport = Recorder()
    assert await run_reminder_pass(moment, transport=transport) == 1
    assert transport.messages[0]["body"] == _body(
        [
            _line("Alpha", "Zebra", "1h"),
            _line("Alpha", "Alpha", "1h"),
            _line("Bravo", "Ungrouped", "1h"),
        ]
    )


async def test_off_sends_nothing(smtp: None) -> None:
    now = datetime(2026, 5, 1, 12, tzinfo=UTC)
    async with session_factory() as session:
        created = await signup(session, "Ada", "off-reminder@example.com", _PASSWORD)
        monitor = await _add_monitor(
            session,
            created.workspace.id,
            "Heartbeat",
            project_id=None,
            status="down",
            now=now,
        )
        session.add(_incident(created.workspace.id, monitor.id, now - timedelta(days=2), None))
        _enable(created.workspace, "off", now - timedelta(days=3))
        workspace_id = created.workspace.id
        await session.commit()

    transport = Recorder()
    assert await run_reminder_pass(now, transport=transport) == 0
    assert transport.messages == []
    assert (await _state(workspace_id))["reminder_sent_at"] is None


async def test_nothing_down_sends_nothing(smtp: None) -> None:
    now = datetime(2026, 5, 2, 12, tzinfo=UTC)
    async with session_factory() as session:
        created = await signup(session, "Ada", "empty-down@example.com", _PASSWORD)
        workspace_id = created.workspace.id
        await _add_monitor(
            session, workspace_id, "Silent", project_id=None, status="down", now=now
        )
        closed = await _add_monitor(
            session, workspace_id, "Closed", project_id=None, status="down", now=now
        )
        awake = await _add_monitor(
            session, workspace_id, "Awake", project_id=None, status="up", now=now
        )
        session.add(
            _incident(workspace_id, closed.id, now - timedelta(days=3), now - timedelta(days=1))
        )
        session.add(_incident(workspace_id, awake.id, now - timedelta(hours=3), None))
        _enable(created.workspace, "hourly", now - timedelta(days=4))
        await session.commit()

    transport = Recorder()
    assert await run_reminder_pass(now, transport=transport) == 0
    assert transport.messages == []
    assert (await _state(workspace_id))["reminder_sent_at"] is None


async def test_a_failed_send_is_retried_once(
    smtp: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2026, 5, 3, 12, tzinfo=UTC)
    async with session_factory() as session:
        created = await signup(session, "Ada", "retry-reminder@example.com", _PASSWORD)
        monitor = await _add_monitor(
            session,
            created.workspace.id,
            "Heartbeat",
            project_id=None,
            status="down",
            now=now,
        )
        session.add(_incident(created.workspace.id, monitor.id, now - timedelta(hours=3), None))
        _enable(created.workspace, "hourly", now - timedelta(days=1))
        workspace_id = created.workspace.id
        monitor_id = monitor.id
        await session.commit()

    failing = Recorder(error=RuntimeError("smtp down"))
    with caplog.at_level(logging.ERROR):
        assert await run_reminder_pass(now, transport=failing) == 0
    assert len(failing.messages) == 1
    assert (await _state(workspace_id))["reminder_sent_at"] is None
    assert str(workspace_id) in caplog.text
    assert "super-secret-password" not in caplog.text
    async with session_factory() as session:
        stored = await session.get(Monitor, monitor_id)
        assert stored is not None
        assert stored.status == "down"

    transport = Recorder()
    assert await run_reminder_pass(now, transport=transport) == 1
    assert len(transport.messages) == 1
    assert (await _state(workspace_id))["reminder_sent_at"] == now
    assert await run_reminder_pass(now + timedelta(minutes=5), transport=transport) == 0
    assert len(transport.messages) == 1
    assert await _count(Event) == 0
    assert await _count(Notification) == 0


async def test_a_not_due_workspace_does_not_block_another(smtp: None) -> None:
    now = datetime(2026, 7, 1, 12, tzinfo=UTC)
    async with session_factory() as session:
        first = await signup(session, "Ada", "waiting@example.com", _PASSWORD)
        second = await signup(session, "Bea", "ready@example.com", _PASSWORD)
        if first.workspace.id < second.workspace.id:
            waiting, ready, ready_email = first, second, "ready@example.com"
        else:
            waiting, ready, ready_email = second, first, "waiting@example.com"
        for workspace, started in (
            (waiting, now - timedelta(seconds=30)),
            (ready, now - timedelta(hours=2)),
        ):
            monitor = await _add_monitor(
                session,
                workspace.workspace.id,
                "Heartbeat",
                project_id=None,
                status="down",
                now=now,
            )
            session.add(_incident(workspace.workspace.id, monitor.id, started, None))
            _enable(workspace.workspace, "hourly", now - timedelta(days=2))
        waiting_id = waiting.workspace.id
        ready_id = ready.workspace.id
        await session.commit()

    transport = Recorder()
    assert await run_reminder_pass(now, transport=transport) == 1
    assert [message["recipient"] for message in transport.messages] == [ready_email]
    assert (await _state(waiting_id))["reminder_sent_at"] is None
    assert (await _state(ready_id))["reminder_sent_at"] == now
    assert await run_reminder_pass(now + timedelta(minutes=10), transport=transport) == 0
    assert len(transport.messages) == 1


async def test_one_pass_sends_one_workspace(smtp: None) -> None:
    now = datetime(2026, 7, 2, 12, tzinfo=UTC)
    async with session_factory() as session:
        first = await signup(session, "Ada", "first-reminder@example.com", _PASSWORD)
        second = await signup(session, "Bea", "second-reminder@example.com", _PASSWORD)
        for created, email in (
            (first, "first-reminder@example.com"),
            (second, "second-reminder@example.com"),
        ):
            monitor = await _add_monitor(
                session,
                created.workspace.id,
                "Heartbeat",
                project_id=None,
                status="down",
                now=now,
            )
            session.add(
                _incident(created.workspace.id, monitor.id, now - timedelta(hours=2), None)
            )
            _enable(created.workspace, "hourly", now - timedelta(days=2))
        first_id = first.workspace.id
        second_id = second.workspace.id
        await session.commit()

    earlier_id, earlier_email, later_id = (
        (first_id, "first-reminder@example.com", second_id)
        if first_id < second_id
        else (second_id, "second-reminder@example.com", first_id)
    )
    transport = Recorder()
    assert await run_reminder_pass(now, transport=transport) == 1
    assert transport.messages[0]["recipient"] == earlier_email
    assert (await _state(earlier_id))["reminder_sent_at"] == now
    assert (await _state(later_id))["reminder_sent_at"] is None
    assert await run_reminder_pass(now, transport=transport) == 1
    assert len(transport.messages) == 2
    assert (await _state(later_id))["reminder_sent_at"] == now
    assert await run_reminder_pass(now, transport=transport) == 0


async def test_overlapping_passes_send_one_email(smtp: None) -> None:
    now = datetime(2026, 7, 3, 12, tzinfo=UTC)
    async with session_factory() as session:
        created = await signup(session, "Ada", "overlap-reminder@example.com", _PASSWORD)
        monitor = await _add_monitor(
            session,
            created.workspace.id,
            "Heartbeat",
            project_id=None,
            status="down",
            now=now,
        )
        session.add(_incident(created.workspace.id, monitor.id, now - timedelta(hours=2), None))
        _enable(created.workspace, "hourly", now - timedelta(days=2))
        workspace_id = created.workspace.id
        await session.commit()

    slow = Slow()
    first = asyncio.create_task(run_reminder_pass(now, transport=slow))
    await asyncio.wait_for(slow.entered.wait(), timeout=5)
    second = asyncio.create_task(run_reminder_pass(now, transport=Recorder()))
    assert await asyncio.wait_for(second, timeout=5) == 0
    assert slow.calls == ["overlap-reminder@example.com"]
    slow.release.set()
    assert await asyncio.wait_for(first, timeout=5) == 1
    assert len(slow.calls) == 1
    assert (await _state(workspace_id))["reminder_sent_at"] == now


async def test_daily_interval_is_twenty_four_hours(smtp: None) -> None:
    started = datetime(2026, 3, 1, 15, tzinfo=UTC)
    async with session_factory() as session:
        created = await signup(session, "Ada", "daily@example.com", _PASSWORD)
        monitor = await _add_monitor(
            session,
            created.workspace.id,
            "Heartbeat",
            project_id=None,
            status="down",
            now=started,
        )
        session.add(_incident(created.workspace.id, monitor.id, started, None))
        _enable(created.workspace, "daily", started)
        workspace_id = created.workspace.id
        await session.commit()

    transport = Recorder()
    almost = started + timedelta(hours=24) - timedelta(seconds=1)
    assert await run_reminder_pass(almost, transport=transport) == 0
    assert transport.messages == []
    assert (await _state(workspace_id))["reminder_sent_at"] is None
    due = started + timedelta(hours=24)
    assert await run_reminder_pass(due, transport=transport) == 1
    assert transport.messages[0]["body"] == _body([_line("Heartbeat", "Ungrouped", "24h")])
    assert (await _state(workspace_id))["reminder_sent_at"] == due


async def test_unconfigured_smtp_logs_the_workspace_and_leaves_the_timestamp(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(settings, "smtp_host", "   ")
    monkeypatch.setattr(settings, "smtp_from", "reports@example.com")
    monkeypatch.setattr(settings, "smtp_password", "super-secret-password")
    now = datetime(2026, 5, 4, 12, tzinfo=UTC)
    async with session_factory() as session:
        created = await signup(session, "Ada", "nosmtp-reminder@example.com", _PASSWORD)
        monitor = await _add_monitor(
            session,
            created.workspace.id,
            "Heartbeat",
            project_id=None,
            status="down",
            now=now,
        )
        session.add(_incident(created.workspace.id, monitor.id, now - timedelta(hours=2), None))
        _enable(created.workspace, "hourly", now - timedelta(days=1))
        workspace_id = created.workspace.id
        await session.commit()

    transport = Recorder()
    with caplog.at_level(logging.WARNING):
        assert await run_reminder_pass(now, transport=transport) == 0
    assert transport.messages == []
    assert (await _state(workspace_id))["reminder_sent_at"] is None
    assert str(workspace_id) in caplog.text
    assert "super-secret-password" not in caplog.text


async def test_run_once_sends_the_report_then_the_reminder(smtp: None) -> None:
    moment = datetime(2026, 3, 1, 1, tzinfo=UTC)
    async with session_factory() as session:
        created = await signup(session, "Ada", "both-passes@example.com", _PASSWORD)
        monitor = await _add_monitor(
            session,
            created.workspace.id,
            "Heartbeat",
            project_id=None,
            status="down",
            now=moment,
        )
        session.add(_incident(created.workspace.id, monitor.id, moment - timedelta(hours=2), None))
        created.workspace.report = "monthly"
        created.workspace.report_enabled_at = datetime(2026, 2, 1, tzinfo=UTC)
        _enable(created.workspace, "hourly", moment - timedelta(days=2))
        workspace_id = created.workspace.id
        await session.commit()

    transport = Recorder()
    await run_once(moment, transport=transport)
    assert [message["subject"] for message in transport.messages] == [
        "Alerty monthly report",
        _subject(1),
    ]
    assert (await _state(workspace_id))["report_sent_period"] == "monthly:2026-03"
    assert (await _state(workspace_id))["reminder_sent_at"] == moment
    assert await _count(Event) == 0
    assert await _count(Notification) == 0

    await run_once(moment, transport=transport)
    assert len(transport.messages) == 2


async def test_report_failure_still_sends_the_reminder(
    smtp: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def boom(now: datetime | None = None, transport: object = None) -> int:
        raise RuntimeError("report failed")

    monkeypatch.setattr("services.worker.main.run_report_pass", boom)
    moment = datetime(2026, 9, 1, 12, tzinfo=UTC)
    async with session_factory() as session:
        created = await signup(session, "Ada", "report-boom@example.com", _PASSWORD)
        monitor = await _add_monitor(
            session,
            created.workspace.id,
            "Heartbeat",
            project_id=None,
            status="down",
            now=moment,
        )
        session.add(_incident(created.workspace.id, monitor.id, moment - timedelta(hours=2), None))
        _enable(created.workspace, "hourly", moment - timedelta(days=1))
        await session.commit()

    transport = Recorder()
    with caplog.at_level(logging.ERROR):
        await run_once(moment, transport=transport)
    assert "workspace report pass failed" in caplog.text
    assert [message["subject"] for message in transport.messages] == [_subject(1)]


async def test_reminder_failure_does_not_undo_a_down_monitor(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def boom(now: datetime | None = None, transport: object = None) -> int:
        raise RuntimeError("reminder failed")

    monkeypatch.setattr("services.worker.main.run_reminder_pass", boom)
    moment = datetime(2026, 3, 13, 15, tzinfo=UTC)
    async with session_factory() as session:
        created = await signup(session, "Ada", "reminder-boom@example.com", _PASSWORD)
        monitor = await _add_monitor(
            session,
            created.workspace.id,
            "Heartbeat",
            project_id=None,
            status="up",
            now=moment,
        )
        monitor.next_expected_at = moment - timedelta(minutes=1)
        monitor_id = monitor.id
        await session.commit()

    with caplog.at_level(logging.ERROR):
        await run_once(moment)
    assert "down reminder pass failed" in caplog.text
    async with session_factory() as session:
        stored = await session.get(Monitor, monitor_id)
        assert stored is not None
        assert stored.status == "down"
