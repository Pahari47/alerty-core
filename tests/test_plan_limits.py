"""Plan limits follow the plans row. Changing the row changes the API."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from httpx import AsyncClient
from sqlalchemy import func, select

from alertify.db.models.delivery import Channel
from alertify.db.models.enums import PingKind
from alertify.db.models.identity import Workspace
from alertify.db.models.monitoring import Monitor, Ping
from alertify.db.models.plan import Plan
from alertify.db.session import session_factory
from tests.conftest import confirm_signup

UTC = timezone.utc
_PASSWORD = "correct-horse"
_FREE_PLAN_ID = uuid.UUID("b7c1e4a0-6d28-4f5a-9c31-0a8e2f6d4b17")
_PLAN_FIELDS = (
    "max_monitors",
    "min_interval_seconds",
    "history_retention_days",
    "allowed_channels",
)
_FIVE_MINUTES = {"type": "interval", "every": 5, "unit": "minutes"}
_ONE_MINUTE = {"type": "interval", "every": 1, "unit": "minutes"}
_TWO_MINUTES = {"type": "interval", "every": 2, "unit": "minutes"}
_EACH_MINUTE = {"type": "cron", "expression": "* * * * *", "timezone": "UTC"}
_HOURLY = {"type": "cron", "expression": "0 * * * *", "timezone": "UTC"}
_SLACK = {
    "name": "Slack",
    "type": "slack",
    "config": {"webhook_url": "https://hooks.slack.com/services/T00/B00/secret"},
}
_EMAIL = {"name": "Email", "type": "email", "config": {"to": "ada@example.com"}}


def _monitor(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "Nightly backup",
        "grace_period_seconds": 300,
        "schedule": _FIVE_MINUTES,
    }
    payload.update(overrides)
    return payload


async def _signup(client: AsyncClient, *, email: str = "ada@example.com") -> dict[str, object]:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    return await confirm_signup(client, email)


async def _count(model: type) -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def _plan_values() -> dict[str, object]:
    async with session_factory() as session:
        plan = await session.get(Plan, _FREE_PLAN_ID)
        assert plan is not None
        values: dict[str, object] = {}
        for name in _PLAN_FIELDS:
            value = getattr(plan, name)
            if name == "allowed_channels":
                value = list(value)
            values[name] = value
        return values


async def _write_plan(**fields: object) -> None:
    unknown = set(fields) - set(_PLAN_FIELDS)
    if unknown:
        raise AssertionError(f"Unknown plan fields: {sorted(unknown)}")
    async with session_factory() as session:
        plan = await session.get(Plan, _FREE_PLAN_ID)
        assert plan is not None
        for name, value in fields.items():
            setattr(plan, name, value)
        await session.commit()


@asynccontextmanager
async def _changed_plan(**fields: object) -> AsyncIterator[None]:
    original = await _plan_values()
    await _write_plan(**fields)
    try:
        yield
    finally:
        await _write_plan(**original)


async def test_monitor_cap_follows_the_plan_row(client: AsyncClient) -> None:
    await _signup(client)
    async with _changed_plan(max_monitors=1):
        first = await client.post("/v1/monitors", json=_monitor(name="One"))
        assert first.status_code == 201
        rejected = await client.post("/v1/monitors", json=_monitor(name="Two"))
        assert rejected.status_code == 400
        assert rejected.json() == {"detail": "Plan monitor limit is 1."}
        assert await _count(Monitor) == 1


async def test_schedule_limit_follows_the_plan_row(client: AsyncClient) -> None:
    await _signup(client)
    assert (await _plan_values())["min_interval_seconds"] == 60
    minute = _monitor(name="Each minute", schedule=_ONE_MINUTE)
    created = await client.post("/v1/monitors", json=minute)
    assert created.status_code == 201
    monitor_id = created.json()["id"]

    async with _changed_plan(min_interval_seconds=300):
        rejected = await client.post("/v1/monitors", json=minute)
        assert rejected.status_code == 400
        assert rejected.json() == {"detail": "Plan minimum interval is 300 seconds."}
        assert await _count(Monitor) == 1

        allowed = await client.post(
            "/v1/monitors",
            json=_monitor(name="Every five", schedule=_FIVE_MINUTES),
        )
        assert allowed.status_code == 201

        each_minute = await client.post(
            "/v1/monitors",
            json=_monitor(name="Cron minute", schedule=_EACH_MINUTE),
        )
        assert each_minute.status_code == 400
        assert each_minute.json() == {"detail": "Plan minimum interval is 300 seconds."}

        hourly = await client.post(
            "/v1/monitors",
            json=_monitor(name="Cron hour", schedule=_HOURLY),
        )
        assert hourly.status_code == 201
        assert await _count(Monitor) == 3

        renamed = await client.patch(f"/v1/monitors/{monitor_id}", json={"name": "Renamed"})
        assert renamed.status_code == 200
        same = await client.patch(
            f"/v1/monitors/{monitor_id}",
            json={"schedule": _ONE_MINUTE},
        )
        assert same.status_code == 200
        shorter = await client.patch(
            f"/v1/monitors/{monitor_id}",
            json={"schedule": _TWO_MINUTES},
        )
        assert shorter.status_code == 400
        assert shorter.json() == {"detail": "Plan minimum interval is 300 seconds."}

        async with session_factory() as session:
            monitor = await session.get(Monitor, uuid.UUID(monitor_id))
            assert monitor is not None
            assert monitor.interval_seconds == 60
            assert monitor.name == "Renamed"


async def test_channel_type_limit_follows_the_plan_row(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/channels", json=_SLACK)
    assert created.status_code == 201
    slack_id = created.json()["id"]

    async with _changed_plan(allowed_channels=["email"]):
        rejected = await client.post("/v1/channels", json=_SLACK | {"name": "Other Slack"})
        assert rejected.status_code == 400
        assert rejected.json() == {"detail": "Plan does not allow slack channels."}
        assert await _count(Channel) == 2

        email = await client.post("/v1/channels", json=_EMAIL)
        assert email.status_code == 201
        listed = await client.get("/v1/channels")
        assert listed.status_code == 200
        by_id = {item["id"]: item["type"] for item in listed.json()}
        assert by_id[slack_id] == "slack"
        assert by_id[email.json()["id"]] == "email"


async def test_ping_history_is_filtered_and_not_deleted(client: AsyncClient) -> None:
    signed_up = await _signup(client)
    assert (await _plan_values())["history_retention_days"] == 14
    created = await client.post("/v1/monitors", json=_monitor())
    assert created.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    workspace_id = uuid.UUID(str(signed_up["workspace"]["id"]))
    now = datetime.now(UTC)
    old_id = uuid.uuid4()
    recent_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            Ping(
                id=old_id,
                workspace_id=workspace_id,
                monitor_id=monitor_id,
                kind=PingKind.SUCCESS.value,
                received_at=now - timedelta(days=10),
            )
        )
        session.add(
            Ping(
                id=recent_id,
                workspace_id=workspace_id,
                monitor_id=monitor_id,
                kind=PingKind.FAIL.value,
                received_at=now,
            )
        )
        await session.commit()

    listed = await client.get(f"/v1/monitors/{monitor_id}/pings")
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [str(recent_id), str(old_id)]

    async with _changed_plan(history_retention_days=7):
        windowed = await client.get(f"/v1/monitors/{monitor_id}/pings")
        assert windowed.status_code == 200
        assert [item["id"] for item in windowed.json()] == [str(recent_id)]
        async with session_factory() as session:
            stored = list(
                await session.scalars(select(Ping).where(Ping.monitor_id == monitor_id))
            )
        assert {row.id for row in stored} == {old_id, recent_id}


async def test_signup_assigns_the_default_plan(client: AsyncClient) -> None:
    signed_up = await _signup(client)
    workspace_id = uuid.UUID(str(signed_up["workspace"]["id"]))
    async with session_factory() as session:
        workspace = await session.get(Workspace, workspace_id)
        assert workspace is not None
        plan = await session.get(Plan, workspace.plan_id)
        assert plan is not None
        assert plan.is_default is True
        assert workspace.plan_id == _FREE_PLAN_ID
        assert plan.code == "free"


async def test_paused_monitors_count_toward_the_cap(client: AsyncClient) -> None:
    await _signup(client)
    async with _changed_plan(max_monitors=1):
        first = await client.post("/v1/monitors", json=_monitor(name="Paused"))
        assert first.status_code == 201
        paused = await client.post(f"/v1/monitors/{first.json()['id']}/pause")
        assert paused.status_code == 200
        assert paused.json()["status"] == "paused"
        rejected = await client.post("/v1/monitors", json=_monitor(name="Second"))
        assert rejected.status_code == 400
        assert rejected.json() == {"detail": "Plan monitor limit is 1."}
        assert await _count(Monitor) == 1
