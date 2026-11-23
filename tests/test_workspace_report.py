"""Workspace report setting and the worker's weekly or monthly email."""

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
from alertify.reports.format import ReportedMonitor, format_duration, monitor_line, render_report
from alertify.reports.schedule import (
    as_utc,
    due_period_key,
    intersection_seconds,
    month_windows,
    monthly_period,
    weekly_period,
)
from services.worker.main import run_once, run_report_pass
from tests.conftest import _open_client, confirm_signup

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_DASH = " \u2014 "
_NOW = datetime(2026, 3, 1, 1, 1, 5, tzinfo=UTC)
_ENABLED = datetime(2026, 2, 1, tzinfo=UTC)
_MONDAY = datetime(2026, 3, 16, tzinfo=UTC)


class Recorder:
    def __init__(self, error: BaseException | None = None) -> None:
        self.messages: list[dict[str, object]] = []
        self.error = error

    async def send_mail(self, **kwargs: object) -> None:
        if self.error is not None and not self.messages:
            self.messages.append(kwargs)
            raise self.error
        self.messages.append(kwargs)


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_port", 2525)
    monkeypatch.setattr(settings, "smtp_username", "report-user")
    monkeypatch.setattr(settings, "smtp_password", "super-secret-password")
    monkeypatch.setattr(settings, "smtp_from", "reports@example.com")
    monkeypatch.setattr(settings, "smtp_starttls", False)


def _line(
    name: str,
    status: str,
    this_count: int,
    this_duration: str,
    last_count: int,
    last_duration: str,
) -> str:
    this_word = "downtime" if this_count == 1 else "downtimes"
    last_word = "downtime" if last_count == 1 else "downtimes"
    return (
        f"{name}{_DASH}{status}{_DASH}"
        f"this month {this_count} {this_word}, {this_duration}{_DASH}"
        f"last month {last_count} {last_word}, {last_duration}"
    )


def _body(title: str, summary: str, groups: list[tuple[str, list[str]]]) -> str:
    lines = [title, summary, ""]
    for index, (name, monitors) in enumerate(groups):
        if index:
            lines.append("")
        lines.append(name)
        lines.extend(monitors)
    return "\n".join(lines) + "\n"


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
            "report": workspace.report,
            "report_enabled_at": workspace.report_enabled_at,
            "report_sent_period": workspace.report_sent_period,
            "name": workspace.name,
        }


async def _set_report(
    workspace_id: uuid.UUID,
    report: str,
    enabled_at: datetime | None,
    sent_period: str | None = None,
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


async def test_duration_words_and_report_text() -> None:
    assert [format_duration(seconds) for seconds in (0, 1, 59, 60, 3599, 3600, 3660, 3661, 7200)] == [
        "0s",
        "1s",
        "59s",
        "1m 0s",
        "59m 59s",
        "1h",
        "1h 1m",
        "1h 1m",
        "2h",
    ]
    assert monitor_line(ReportedMonitor("Backup", "up", 2, 105, 1, 90)) == (
        "Backup \u2014 Up \u2014 this month 2 downtimes, 1m 45s \u2014 last month 1 downtime, 1m 30s"
    )
    assert monitor_line(ReportedMonitor("Loose", "new", 0, 0, 0, 0)) == _line(
        "Loose", "New", 0, "0s", 0, "0s"
    )
    counted = [
        ("Alpha", [ReportedMonitor("A", "down", 1, 45, 0, 0)]),
        ("Ungrouped", [ReportedMonitor("B", "paused", 0, 0, 0, 0)]),
    ]
    subject, body = render_report("weekly", counted)
    assert subject == "Alerty weekly report"
    one = [("Ungrouped", [ReportedMonitor("Heartbeat", "up", 0, 0, 0, 0)])]
    assert render_report("monthly", one)[1].splitlines()[1] == "1 monitor. 0 down. Downtime 0s."
    assert body == (
        "Alerty weekly report\n"
        "2 monitors. 1 down. Downtime 45s.\n"
        "\n"
        "Alpha\n"
        "A \u2014 Down \u2014 this month 1 downtime, 45s \u2014 last month 0 downtimes, 0s\n"
        "\n"
        "Ungrouped\n"
        "B \u2014 Paused \u2014 this month 0 downtimes, 0s \u2014 last month 0 downtimes, 0s\n"
    )
    summary_groups = [
        (
            "Clients",
            [
                ReportedMonitor("One", "down", 1, 7200, 0, 0),
                ReportedMonitor("Two", "up", 0, 240, 0, 0),
                ReportedMonitor("Three", "up", 0, 0, 0, 0),
            ],
        )
    ]
    summary_subject, summary_body = render_report("weekly", summary_groups)
    assert summary_subject == "Alerty weekly report"
    assert summary_body.splitlines()[1] == "3 monitors. 1 down. Downtime 2h 4m."
    assert subject == body.splitlines()[0]
    assert body.endswith("\n")
    assert not body.endswith("\n\n")


def test_period_is_due_only_at_or_after_it_was_enabled() -> None:
    monday, weekly_key = weekly_period(datetime(2026, 3, 18, 15, tzinfo=UTC))
    assert monday == _MONDAY
    assert monday.weekday() == 0
    assert weekly_key == "weekly:2026-W12"
    assert due_period_key("weekly", monday, monday) == weekly_key
    assert due_period_key("weekly", monday + timedelta(seconds=1), monday + timedelta(hours=12)) is None
    assert (
        due_period_key("weekly", monday + timedelta(days=1), monday + timedelta(days=2)) is None
    )
    next_monday = monday + timedelta(days=7)
    assert due_period_key("weekly", monday + timedelta(seconds=1), next_monday) == weekly_period(next_monday)[1]

    due, monthly_key = monthly_period(datetime(2026, 3, 15, tzinfo=UTC))
    assert due == datetime(2026, 3, 1, tzinfo=UTC)
    assert monthly_key == "monthly:2026-03"
    assert due_period_key("monthly", due, datetime(2026, 3, 15, tzinfo=UTC)) == monthly_key
    assert due_period_key("monthly", datetime(2026, 3, 2, tzinfo=UTC), datetime(2026, 3, 15, tzinfo=UTC)) is None
    assert due_period_key("monthly", datetime(2026, 3, 2, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC)) == "monthly:2026-04"
    assert due_period_key("off", due, datetime(2026, 3, 15, tzinfo=UTC)) is None
    assert due_period_key("monthly", None, datetime(2026, 3, 15, tzinfo=UTC)) is None

    current, previous = month_windows(datetime(2026, 1, 15, 12, tzinfo=UTC))
    assert current == (
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 15, 12, tzinfo=UTC),
    )
    assert previous == (datetime(2025, 12, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC))

    with pytest.raises(ValueError):
        as_utc(datetime(2026, 3, 16))


def test_incident_slices_are_half_open_and_truncated() -> None:
    previous_start = datetime(2026, 2, 1, tzinfo=UTC)
    month_start = datetime(2026, 3, 1, tzinfo=UTC)
    now = _NOW
    open_start = datetime(2026, 2, 28, 23, tzinfo=UTC)
    previous, previous_counts = intersection_seconds(open_start, now, previous_start, month_start)
    current, current_counts = intersection_seconds(open_start, now, month_start, now)
    assert previous_counts is True
    assert current_counts is True
    assert previous == 3600
    assert current == 3665

    older = datetime(2026, 1, 31, 23, tzinfo=UTC)
    february, february_counts = intersection_seconds(older, now, previous_start, month_start)
    ignored, ignored_counts = intersection_seconds(
        older,
        now,
        datetime(2026, 1, 1, tzinfo=UTC),
        previous_start,
    )
    assert february_counts is True
    assert february == 28 * 86400
    assert ignored_counts is True
    assert ignored == 3600

    zero, zero_counts = intersection_seconds(month_start, month_start, month_start, now)
    assert zero_counts is False
    assert zero == 0
    fraction, fraction_counts = intersection_seconds(
        month_start,
        month_start + timedelta(milliseconds=400),
        month_start,
        now,
    )
    assert fraction_counts is True
    assert fraction == 0
    ended_at_boundary, boundary_counts = intersection_seconds(
        open_start,
        month_start,
        month_start,
        now,
    )
    assert boundary_counts is False
    assert ended_at_boundary == 0


async def test_new_workspace_report_is_off_and_only_an_owner_can_change_it(
    client: AsyncClient,
) -> None:
    created = await _signup_client(client)
    assert set(created["workspace"]) == {"id", "name", "role", "plan_name"}
    assert created["workspace"]["plan_name"] == "Free"
    workspace_id = uuid.UUID(created["workspace"]["id"])

    fetched = await client.get("/v1/workspace")
    assert fetched.status_code == 200
    assert fetched.json() == {
        "id": str(workspace_id),
        "name": "Ada's workspace",
        "report": "off",
        "reminder": "off",
        "ping_key": None,
    }
    assert await _state(workspace_id) == {
        "report": "off",
        "report_enabled_at": None,
        "report_sent_period": None,
        "name": "Ada's workspace",
    }

    first = await client.patch("/v1/workspace", json={"report": "weekly"})
    assert first.status_code == 200
    assert first.json()["report"] == "weekly"
    enabled_at = (await _state(workspace_id))["report_enabled_at"]
    assert isinstance(enabled_at, datetime)
    sentinel = datetime(2020, 1, 1, tzinfo=UTC)
    await _set_report(workspace_id, "weekly", sentinel, "weekly:2020-W01")

    second = await client.patch("/v1/workspace", json={"report": "weekly"})
    assert second.status_code == 200
    assert second.json() == first.json() | {"report": "weekly"}
    assert await _state(workspace_id) == {
        "report": "weekly",
        "report_enabled_at": sentinel,
        "report_sent_period": "weekly:2020-W01",
        "name": "Ada's workspace",
    }

    before = datetime.now(UTC)
    switched = await client.patch("/v1/workspace", json={"report": "monthly"})
    after = datetime.now(UTC)
    assert switched.status_code == 200
    assert switched.json()["report"] == "monthly"
    switched_state = await _state(workspace_id)
    moved = switched_state["report_enabled_at"]
    assert isinstance(moved, datetime)
    assert before <= moved <= after
    assert switched_state["report_sent_period"] == "weekly:2020-W01"

    await _set_report(workspace_id, "monthly", sentinel, "monthly:2026-03")
    turned_off = await client.patch("/v1/workspace", json={"report": "off"})
    assert turned_off.status_code == 200
    assert turned_off.json()["report"] == "off"
    assert await _state(workspace_id) == {
        "report": "off",
        "report_enabled_at": sentinel,
        "report_sent_period": "monthly:2026-03",
        "name": "Ada's workspace",
    }

    async with session_factory() as session:
        membership = await session.scalar(
            select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id)
        )
        assert membership is not None
        membership.role = MemberRole.MEMBER.value
        await session.commit()

    denied = await client.patch("/v1/workspace", json={"report": "weekly"})
    assert denied.status_code == 403
    assert denied.json() == {"detail": "Only an owner can change the workspace."}
    assert await _state(workspace_id) == {
        "report": "off",
        "report_enabled_at": sentinel,
        "report_sent_period": "monthly:2026-03",
        "name": "Ada's workspace",
    }
    still = await client.get("/v1/workspace")
    assert still.status_code == 200
    assert still.json()["report"] == "off"

    for payload in ({"report": "daily"}, {"report": "Weekly"}, {}, {"report": None}):
        rejected = await client.patch("/v1/workspace", json=payload)
        assert rejected.status_code == 422
    assert (await _state(workspace_id))["report"] == "off"


async def test_workspace_report_is_scoped_to_the_caller() -> None:
    async with _open_client() as first, _open_client() as second:
        await _signup_client(first, email="one@example.com")
        await _signup_client(second, email="two@example.com")
        changed = await first.patch("/v1/workspace", json={"report": "weekly"})
        assert changed.status_code == 200
        assert (await first.get("/v1/workspace")).json()["report"] == "weekly"
        other = await second.get("/v1/workspace")
        assert other.status_code == 200
        assert other.json()["report"] == "off"
        assert other.json()["id"] != changed.json()["id"]


async def test_report_value_is_constrained() -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "constraint@example.com", _PASSWORD)
        workspace_id = created.workspace.id
        await session.commit()
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                text("UPDATE workspaces SET report = 'daily' WHERE id = :id"),
                {"id": workspace_id},
            )
            await session.commit()


async def test_monthly_report_groups_monitors_and_splits_open_incidents(smtp: None) -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "ada-monthly@example.com", _PASSWORD)
        workspace_id = created.workspace.id
        winner = User(email="winner@example.com", name="Winner", password_hash=None)
        same_time = User(email="same-time@example.com", name="Same", password_hash=None)
        early_member = User(email="early-member@example.com", name="Member", password_hash=None)
        session.add_all([winner, same_time, early_member])
        await session.flush()
        when = datetime(2026, 1, 1, tzinfo=UTC)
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
                    created_at=datetime(2020, 1, 1, tzinfo=UTC),
                ),
            ]
        )
        alpha = await create_project(session, workspace_id, "Alpha")
        ungrouped_project = await create_project(session, workspace_id, "Ungrouped")
        zebra = await create_project(session, workspace_id, "Zebra")
        backup = await _add_monitor(
            session, workspace_id, "Backup", project_id=alpha.id, status="up", now=_NOW
        )
        sync = await _add_monitor(
            session, workspace_id, "Sync", project_id=alpha.id, status="down", now=_NOW
        )
        await _add_monitor(
            session,
            workspace_id,
            "Zed",
            project_id=ungrouped_project.id,
            status="paused",
            now=_NOW,
        )
        nightly = await _add_monitor(
            session, workspace_id, "Nightly", project_id=zebra.id, status="new", now=_NOW
        )
        aaa = await _add_monitor(
            session, workspace_id, "Aaa", project_id=None, status="new", now=_NOW
        )
        session.add_all(
            [
                _incident(
                    workspace_id,
                    backup.id,
                    datetime(2026, 2, 10, tzinfo=UTC),
                    datetime(2026, 2, 10, 0, 1, 30, tzinfo=UTC),
                ),
                _incident(
                    workspace_id,
                    backup.id,
                    datetime(2026, 2, 11, tzinfo=UTC),
                    datetime(2026, 2, 11, tzinfo=UTC),
                ),
                _incident(
                    workspace_id,
                    backup.id,
                    datetime(2026, 1, 20, tzinfo=UTC),
                    datetime(2026, 1, 21, tzinfo=UTC),
                ),
                _incident(
                    workspace_id,
                    backup.id,
                    datetime(2026, 3, 1, tzinfo=UTC),
                    datetime(2026, 3, 1, 0, 0, 45, tzinfo=UTC),
                ),
                _incident(
                    workspace_id,
                    backup.id,
                    datetime(2026, 3, 1, 0, 10, tzinfo=UTC),
                    datetime(2026, 3, 1, 0, 11, tzinfo=UTC),
                ),
                _incident(workspace_id, sync.id, datetime(2026, 2, 28, 23, tzinfo=UTC), None),
                _incident(workspace_id, nightly.id, datetime(2026, 1, 31, 23, tzinfo=UTC), None),
                _incident(
                    workspace_id,
                    aaa.id,
                    datetime(2026, 2, 15, 12, tzinfo=UTC),
                    datetime(2026, 2, 15, 12, tzinfo=UTC),
                ),
                _incident(
                    workspace_id,
                    aaa.id,
                    datetime(2026, 3, 1, 0, 30, tzinfo=UTC),
                    datetime(2026, 3, 1, 0, 31, tzinfo=UTC),
                ),
            ]
        )
        created.workspace.report = "monthly"
        created.workspace.report_enabled_at = _ENABLED
        await session.commit()

    transport = Recorder()
    assert await run_report_pass(_NOW, transport=transport) == 1
    assert len(transport.messages) == 1
    message = transport.messages[0]
    assert message["recipient"] == "winner@example.com"
    assert message["subject"] == "Alerty monthly report"
    assert message["host"] == "smtp.example.com"
    assert message["port"] == 2525
    assert message["username"] == "report-user"
    assert message["password"] == "super-secret-password"
    assert message["sender"] == "reports@example.com"
    assert message["starttls"] is False
    expected = _body(
        "Alerty monthly report",
        "5 monitors. 1 down. Downtime 2h 4m.",
        [
            (
                "Alpha",
                [
                    _line("Backup", "Up", 2, "1m 45s", 1, "1m 30s"),
                    _line("Sync", "Down", 1, "1h 1m", 1, "1h"),
                ],
            ),
            ("Ungrouped", [_line("Zed", "Paused", 0, "0s", 0, "0s")]),
            ("Zebra", [_line("Nightly", "New", 1, "1h 1m", 1, "672h")]),
            ("Ungrouped", [_line("Aaa", "New", 1, "1m 0s", 0, "0s")]),
        ],
    )
    assert message["body"] == expected
    assert "5 monitors. 1 down. Downtime 2h 4m." in str(message["html"])
    assert "This message was sent by Alerty." in str(message["html"])
    assert "Sync" in str(message["html"])
    assert message["subject"] == str(message["body"]).splitlines()[0]
    assert await _state(workspace_id) == {
        "report": "monthly",
        "report_enabled_at": _ENABLED,
        "report_sent_period": "monthly:2026-03",
        "name": "Ada's workspace",
    }
    assert await _count(Event) == 0
    assert await _count(Notification) == 0
    assert await _count(Channel) == 1

    assert await run_report_pass(_NOW, transport=transport) == 0
    assert len(transport.messages) == 1
    assert (await _state(workspace_id))["report_sent_period"] == "monthly:2026-03"


async def test_off_no_monitors_and_no_owner_send_nothing(smtp: None) -> None:
    async with session_factory() as session:
        off = await signup(session, "Ada", "off@example.com", _PASSWORD)
        empty = await signup(session, "Bea", "empty@example.com", _PASSWORD)
        ownerless = await signup(session, "Cy", "ownerless@example.com", _PASSWORD)
        await _add_monitor(
            session, off.workspace.id, "Kept", project_id=None, status="up", now=_NOW
        )
        await _add_monitor(
            session, ownerless.workspace.id, "Kept", project_id=None, status="up", now=_NOW
        )
        off.workspace.report = "off"
        off.workspace.report_enabled_at = _ENABLED
        empty.workspace.report = "monthly"
        empty.workspace.report_enabled_at = _ENABLED
        ownerless.workspace.report = "monthly"
        ownerless.workspace.report_enabled_at = _ENABLED
        membership = await session.scalar(
            select(WorkspaceMember).where(WorkspaceMember.workspace_id == ownerless.workspace.id)
        )
        assert membership is not None
        membership.role = MemberRole.MEMBER.value
        off_id = off.workspace.id
        empty_id = empty.workspace.id
        ownerless_id = ownerless.workspace.id
        await session.commit()

    transport = Recorder()
    assert await run_report_pass(_NOW, transport=transport) == 0
    assert transport.messages == []
    assert (await _state(off_id))["report_sent_period"] is None
    assert (await _state(empty_id))["report_sent_period"] is None
    assert (await _state(ownerless_id))["report_sent_period"] is None


async def test_enabling_during_the_month_waits_until_the_next_month(smtp: None) -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "later@example.com", _PASSWORD)
        await _add_monitor(
            session, created.workspace.id, "Heartbeat", project_id=None, status="up", now=_NOW
        )
        created.workspace.report = "monthly"
        created.workspace.report_enabled_at = datetime(2026, 3, 2, tzinfo=UTC)
        workspace_id = created.workspace.id
        await session.commit()

    transport = Recorder()
    assert await run_report_pass(datetime(2026, 3, 15, tzinfo=UTC), transport=transport) == 0
    assert transport.messages == []
    assert (await _state(workspace_id))["report_sent_period"] is None

    april = datetime(2026, 4, 1, tzinfo=UTC)
    assert await run_report_pass(april, transport=transport) == 1
    assert len(transport.messages) == 1
    assert transport.messages[0]["subject"] == "Alerty monthly report"
    assert transport.messages[0]["body"] == _body(
        "Alerty monthly report",
        "1 monitor. 0 down. Downtime 0s.",
        [("Ungrouped", [_line("Heartbeat", "Up", 0, "0s", 0, "0s")])],
    )
    assert (await _state(workspace_id))["report_sent_period"] == "monthly:2026-04"
    assert await run_report_pass(april, transport=transport) == 0
    assert len(transport.messages) == 1


async def test_a_failed_send_stays_unsent_until_a_later_pass(smtp: None, caplog: pytest.LogCaptureFixture) -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "retry@example.com", _PASSWORD)
        await _add_monitor(
            session, created.workspace.id, "Heartbeat", project_id=None, status="down", now=_NOW
        )
        created.workspace.report = "monthly"
        created.workspace.report_enabled_at = _ENABLED
        workspace_id = created.workspace.id
        await session.commit()

    failing = Recorder(error=RuntimeError("smtp down"))
    with caplog.at_level(logging.ERROR):
        assert await run_report_pass(_NOW, transport=failing) == 0
    assert len(failing.messages) == 1
    assert (await _state(workspace_id))["report_sent_period"] is None
    assert "super-secret-password" not in caplog.text
    assert str(workspace_id) in caplog.text

    transport = Recorder()
    assert await run_report_pass(_NOW, transport=transport) == 1
    assert len(transport.messages) == 1
    assert (await _state(workspace_id))["report_sent_period"] == "monthly:2026-03"
    assert await run_report_pass(_NOW, transport=transport) == 0
    assert len(transport.messages) == 1
    assert await _count(Event) == 0
    assert await _count(Notification) == 0


async def test_weekly_report_follows_monday_utc(smtp: None) -> None:
    assert _MONDAY.weekday() == 0

    async with session_factory() as session:
        created = await signup(session, "Ada", "weekly@example.com", _PASSWORD)
        await _add_monitor(
            session,
            created.workspace.id,
            "Heartbeat",
            project_id=None,
            status="up",
            now=_MONDAY,
        )
        created.workspace.report = "weekly"
        created.workspace.report_enabled_at = _MONDAY + timedelta(days=1)
        workspace_id = created.workspace.id
        await session.commit()

    transport = Recorder()
    assert await run_report_pass(_MONDAY + timedelta(days=2), transport=transport) == 0
    assert transport.messages == []
    assert (await _state(workspace_id))["report_sent_period"] is None

    next_monday = _MONDAY + timedelta(days=7)
    assert await run_report_pass(next_monday, transport=transport) == 1
    assert transport.messages[0]["subject"] == "Alerty weekly report"
    assert transport.messages[0]["body"].splitlines()[0] == "Alerty weekly report"
    assert (await _state(workspace_id))["report_sent_period"] == weekly_period(next_monday)[1]
    assert await run_report_pass(next_monday + timedelta(hours=3), transport=transport) == 0
    assert len(transport.messages) == 1


async def test_weekly_enabled_at_monday_sends_that_week(smtp: None) -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "monday@example.com", _PASSWORD)
        await _add_monitor(
            session, created.workspace.id, "Heartbeat", project_id=None, status="new", now=_MONDAY
        )
        created.workspace.report = "weekly"
        created.workspace.report_enabled_at = _MONDAY
        workspace_id = created.workspace.id
        await session.commit()

    transport = Recorder()
    assert await run_report_pass(_MONDAY, transport=transport) == 1
    assert (await _state(workspace_id))["report_sent_period"] == "weekly:2026-W12"
    assert await run_report_pass(_MONDAY + timedelta(days=3), transport=transport) == 0
    assert len(transport.messages) == 1


async def test_weekly_enabled_one_second_after_monday_skips_that_week(smtp: None) -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "after-monday@example.com", _PASSWORD)
        await _add_monitor(
            session, created.workspace.id, "Heartbeat", project_id=None, status="paused", now=_MONDAY
        )
        created.workspace.report = "weekly"
        created.workspace.report_enabled_at = _MONDAY + timedelta(seconds=1)
        workspace_id = created.workspace.id
        await session.commit()

    transport = Recorder()
    assert await run_report_pass(_MONDAY + timedelta(hours=12), transport=transport) == 0
    assert transport.messages == []
    assert (await _state(workspace_id))["report_sent_period"] is None
    next_monday = _MONDAY + timedelta(days=7)
    assert await run_report_pass(next_monday, transport=transport) == 1
    assert (await _state(workspace_id))["report_sent_period"] == weekly_period(next_monday)[1]


async def test_unconfigured_smtp_logs_the_workspace_and_leaves_the_period(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(settings, "smtp_host", "   ")
    monkeypatch.setattr(settings, "smtp_from", "reports@example.com")
    monkeypatch.setattr(settings, "smtp_password", "super-secret-password")
    async with session_factory() as session:
        created = await signup(session, "Ada", "nosmtp@example.com", _PASSWORD)
        await _add_monitor(
            session, created.workspace.id, "Heartbeat", project_id=None, status="up", now=_NOW
        )
        created.workspace.report = "monthly"
        created.workspace.report_enabled_at = _ENABLED
        workspace_id = created.workspace.id
        await session.commit()

    transport = Recorder()
    with caplog.at_level(logging.WARNING):
        assert await run_report_pass(_NOW, transport=transport) == 0
    assert transport.messages == []
    assert (await _state(workspace_id))["report_sent_period"] is None
    assert str(workspace_id) in caplog.text
    assert "super-secret-password" not in caplog.text


async def test_a_workspace_with_no_monitors_does_not_block_another(smtp: None) -> None:
    async with session_factory() as session:
        first = await signup(session, "Ada", "empty-first@example.com", _PASSWORD)
        second = await signup(session, "Bea", "filled@example.com", _PASSWORD)
        if first.workspace.id < second.workspace.id:
            empty, filled, filled_email = first, second, "filled@example.com"
        else:
            empty, filled, filled_email = second, first, "empty-first@example.com"
        await _add_monitor(
            session, filled.workspace.id, "Heartbeat", project_id=None, status="up", now=_NOW
        )
        empty.workspace.report = "monthly"
        empty.workspace.report_enabled_at = _ENABLED
        filled.workspace.report = "monthly"
        filled.workspace.report_enabled_at = _ENABLED
        empty_id = empty.workspace.id
        filled_id = filled.workspace.id
        await session.commit()

    transport = Recorder()
    assert await run_report_pass(_NOW, transport=transport) == 1
    assert [message["recipient"] for message in transport.messages] == [filled_email]
    assert (await _state(empty_id))["report_sent_period"] is None
    assert (await _state(filled_id))["report_sent_period"] == "monthly:2026-03"
    assert await run_report_pass(_NOW, transport=transport) == 0
    assert len(transport.messages) == 1


async def test_one_pass_sends_one_workspace(smtp: None) -> None:
    async with session_factory() as session:
        first = await signup(session, "Ada", "first@example.com", _PASSWORD)
        second = await signup(session, "Bea", "second@example.com", _PASSWORD)
        await _add_monitor(
            session, first.workspace.id, "One", project_id=None, status="up", now=_NOW
        )
        await _add_monitor(
            session, second.workspace.id, "Two", project_id=None, status="up", now=_NOW
        )
        for workspace, email in (
            (first.workspace, "first@example.com"),
            (second.workspace, "second@example.com"),
        ):
            workspace.report = "monthly"
            workspace.report_enabled_at = _ENABLED
        first_id = first.workspace.id
        second_id = second.workspace.id
        await session.commit()

    earlier_id, earlier_email, later_id = (
        (first_id, "first@example.com", second_id)
        if first_id < second_id
        else (second_id, "second@example.com", first_id)
    )
    transport = Recorder()
    assert await run_report_pass(_NOW, transport=transport) == 1
    assert transport.messages[0]["recipient"] == earlier_email
    assert (await _state(earlier_id))["report_sent_period"] == "monthly:2026-03"
    assert (await _state(later_id))["report_sent_period"] is None
    assert await run_report_pass(_NOW, transport=transport) == 1
    assert len(transport.messages) == 2
    assert (await _state(later_id))["report_sent_period"] == "monthly:2026-03"
    assert await run_report_pass(_NOW, transport=transport) == 0


async def test_overlapping_passes_send_one_email(smtp: None) -> None:
    async with session_factory() as session:
        created = await signup(session, "Ada", "overlap@example.com", _PASSWORD)
        await _add_monitor(
            session, created.workspace.id, "Heartbeat", project_id=None, status="up", now=_NOW
        )
        created.workspace.report = "monthly"
        created.workspace.report_enabled_at = _ENABLED
        workspace_id = created.workspace.id
        await session.commit()

    release = asyncio.Event()
    entered = asyncio.Event()
    calls: list[str] = []

    class Slow:
        async def send_mail(self, **kwargs: object) -> None:
            calls.append(str(kwargs["recipient"]))
            entered.set()
            await release.wait()

    first = asyncio.create_task(run_report_pass(_NOW, transport=Slow()))
    await asyncio.wait_for(entered.wait(), timeout=5)
    second = asyncio.create_task(run_report_pass(_NOW, transport=Slow()))
    assert await asyncio.wait_for(second, timeout=5) == 0
    assert calls == ["overlap@example.com"]
    release.set()
    assert await asyncio.wait_for(first, timeout=5) == 1
    assert len(calls) == 1
    assert (await _state(workspace_id))["report_sent_period"] == "monthly:2026-03"


async def test_report_exception_does_not_undo_an_overdue_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(now: datetime | None = None, transport: object = None) -> int:
        raise RuntimeError("report failed")

    monkeypatch.setattr("services.worker.main.run_report_pass", boom)
    moment = datetime(2026, 3, 13, 15, tzinfo=UTC)
    async with session_factory() as session:
        created = await signup(session, "Ada", "overdue@example.com", _PASSWORD)
        monitor = await _add_monitor(
            session,
            created.workspace.id,
            "Heartbeat",
            project_id=None,
            status="up",
            now=moment,
        )
        monitor.next_expected_at = datetime(2026, 3, 13, 14, 59, tzinfo=UTC)
        monitor_id = monitor.id
        await session.commit()

    await run_once(moment)
    async with session_factory() as session:
        stored = await session.get(Monitor, monitor_id)
        assert stored is not None
        assert stored.status == "down"
