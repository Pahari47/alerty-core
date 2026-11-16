"""A monitor's stored channel set. Routes are covered separately."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select

from alertify.auth.service import signup
from alertify.channels import create_channel, delete_channel
from alertify.db.models.delivery import Channel, Event
from alertify.db.models.monitoring import Monitor, MonitorChannel
from alertify.db.session import session_factory
from alertify.monitors import (
    InvalidMonitor,
    MonitorNotFound,
    channel_ids_by_monitor,
    create_monitor,
    list_monitor_channel_ids,
    replace_monitor_channels,
)

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_NOW = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
_SLACK = {"webhook_url": "https://hooks.slack.com/services/T00/B00/secret"}
_WEBHOOK = {"url": "https://ops.example.com/hooks/alertify"}


async def _monitor(email: str) -> tuple[uuid.UUID, uuid.UUID]:
    async with session_factory() as session:
        created = await signup(session, "Ada", email, _PASSWORD)
        monitor = await create_monitor(
            session,
            created.workspace.id,
            name="Nightly backup",
            grace_period_seconds=300,
            project_id=None,
            tags=[],
            schedule=_INTERVAL,
            now=_NOW,
        )
        await session.commit()
        return created.workspace.id, monitor.id


async def _channel(
    workspace_id: uuid.UUID,
    *,
    name: str,
    enabled: bool = True,
    created_at: datetime | None = None,
    channel_type: str = "slack",
    config: dict[str, str] | None = None,
) -> uuid.UUID:
    async with session_factory() as session:
        channel = await create_channel(
            session,
            workspace_id,
            name=name,
            type=channel_type,
            config=_SLACK if config is None else config,
            enabled=enabled,
        )
        if created_at is not None:
            channel.created_at = created_at
        await session.commit()
        return channel.id


async def _ids(workspace_id: uuid.UUID, monitor_id: uuid.UUID) -> list[uuid.UUID]:
    async with session_factory() as session:
        return await list_monitor_channel_ids(session, workspace_id, monitor_id)


async def _memberships(monitor_id: uuid.UUID) -> list[dict[str, uuid.UUID]]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(MonitorChannel)
                .where(MonitorChannel.monitor_id == monitor_id)
                .order_by(MonitorChannel.channel_id)
            )
        ).all()
        return [
            {
                "workspace_id": row.workspace_id,
                "monitor_id": row.monitor_id,
                "channel_id": row.channel_id,
            }
            for row in rows
        ]


async def _monitor_row(monitor_id: uuid.UUID) -> dict[str, object]:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        return {
            "status": monitor.status,
            "name": monitor.name,
            "channels_customized": monitor.channels_customized,
            "next_expected_at": monitor.next_expected_at,
            "last_ping_at": monitor.last_ping_at,
        }


async def _event_count(monitor_id: uuid.UUID) -> int:
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(Event).where(Event.monitor_id == monitor_id)
        )
        return int(count or 0)


async def _replace(
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    channel_ids: list[uuid.UUID],
) -> None:
    async with session_factory() as session:
        await replace_monitor_channels(session, workspace_id, monitor_id, channel_ids)
        await session.commit()


async def test_new_monitor_is_not_customized() -> None:
    workspace_id, monitor_id = await _monitor("fresh@example.com")
    row = await _monitor_row(monitor_id)
    assert row["channels_customized"] is False
    assert row["status"] == "new"
    assert await _ids(workspace_id, monitor_id) == []
    assert await _memberships(monitor_id) == []
    assert await _event_count(monitor_id) == 0

    other_workspace, _other_monitor = await _monitor("other-fresh@example.com")
    async with session_factory() as session:
        with pytest.raises(MonitorNotFound):
            await list_monitor_channel_ids(session, other_workspace, monitor_id)
        await session.rollback()


async def test_replace_stores_one_of_two_channels() -> None:
    workspace_id, monitor_id = await _monitor("one-of-two@example.com")
    later = await _channel(
        workspace_id,
        name="Later",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    earlier = await _channel(
        workspace_id,
        name="Earlier",
        channel_type="webhook",
        config=_WEBHOOK,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    tied_low = await _channel(
        workspace_id,
        name="Tied low",
        created_at=datetime(2026, 3, 1, tzinfo=UTC),
    )
    tied_high = await _channel(
        workspace_id,
        name="Tied high",
        channel_type="webhook",
        config=_WEBHOOK,
        created_at=datetime(2026, 3, 1, tzinfo=UTC),
    )
    before = await _monitor_row(monitor_id)

    await _replace(workspace_id, monitor_id, [later, earlier, tied_high, tied_low])
    assert await _ids(workspace_id, monitor_id) == [
        earlier,
        later,
        *sorted([tied_low, tied_high]),
    ]
    stored = await _memberships(monitor_id)
    assert {row["channel_id"] for row in stored} == {earlier, later, tied_low, tied_high}
    assert {row["workspace_id"] for row in stored} == {workspace_id}
    assert {row["monitor_id"] for row in stored} == {monitor_id}

    await _replace(workspace_id, monitor_id, [later])
    assert await _ids(workspace_id, monitor_id) == [later]
    assert [row["channel_id"] for row in await _memberships(monitor_id)] == [later]

    after = await _monitor_row(monitor_id)
    assert after["channels_customized"] is True
    assert after["status"] == before["status"]
    assert after["name"] == before["name"]
    assert after["next_expected_at"] == before["next_expected_at"]
    assert after["last_ping_at"] == before["last_ping_at"]
    assert await _event_count(monitor_id) == 0

    async with session_factory() as session:
        monitors = (
            await session.scalars(select(Monitor).where(Monitor.id == monitor_id))
        ).all()
        grouped = await channel_ids_by_monitor(session, monitors)
    assert grouped == {monitor_id: [later]}


async def test_empty_list_is_stored_and_customized() -> None:
    workspace_id, monitor_id = await _monitor("empty-set@example.com")
    kept = await _channel(workspace_id, name="Kept")
    await _replace(workspace_id, monitor_id, [kept])
    assert await _ids(workspace_id, monitor_id) == [kept]

    await _replace(workspace_id, monitor_id, [])
    assert await _ids(workspace_id, monitor_id) == []
    assert await _memberships(monitor_id) == []
    row = await _monitor_row(monitor_id)
    assert row["channels_customized"] is True
    assert row["status"] == "new"
    assert await _event_count(monitor_id) == 0


async def test_duplicate_or_foreign_channel_changes_nothing() -> None:
    workspace_id, monitor_id = await _monitor("reject@example.com")
    own = await _channel(workspace_id, name="Own")
    other_workspace, _other_monitor = await _monitor("foreign-channel@example.com")
    foreign = await _channel(other_workspace, name="Foreign")
    unknown = uuid.uuid4()
    await _replace(workspace_id, monitor_id, [own])
    before = await _monitor_row(monitor_id)
    events_before = await _event_count(monitor_id)

    cases = [
        ([own, own], "Channel ids must be unique."),
        ([foreign], "Channel is not in this workspace."),
        ([unknown], "Channel is not in this workspace."),
        ([own, foreign], "Channel is not in this workspace."),
        ([own, unknown], "Channel is not in this workspace."),
    ]
    for channel_ids, message in cases:
        async with session_factory() as session:
            with pytest.raises(InvalidMonitor) as caught:
                await replace_monitor_channels(
                    session,
                    workspace_id,
                    monitor_id,
                    channel_ids,
                )
            assert str(caught.value) == message
            await session.rollback()
        assert await _ids(workspace_id, monitor_id) == [own]
        assert [row["channel_id"] for row in await _memberships(monitor_id)] == [own]
        assert await _monitor_row(monitor_id) == before
        assert await _event_count(monitor_id) == events_before

    fresh_workspace, fresh_monitor = await _monitor("reject-fresh@example.com")
    async with session_factory() as session:
        with pytest.raises(InvalidMonitor) as caught:
            await replace_monitor_channels(
                session,
                fresh_workspace,
                fresh_monitor,
                [own, own],
            )
        assert str(caught.value) == "Channel ids must be unique."
        await session.rollback()
    async with session_factory() as session:
        with pytest.raises(InvalidMonitor) as caught:
            await replace_monitor_channels(
                session,
                fresh_workspace,
                fresh_monitor,
                [foreign],
            )
        assert str(caught.value) == "Channel is not in this workspace."
        await session.rollback()
    fresh = await _monitor_row(fresh_monitor)
    assert fresh["channels_customized"] is False
    assert await _memberships(fresh_monitor) == []

    async with session_factory() as session:
        with pytest.raises(MonitorNotFound):
            await replace_monitor_channels(session, other_workspace, monitor_id, [foreign])
        await session.rollback()
    assert await _ids(workspace_id, monitor_id) == [own]


async def test_disabled_channel_can_be_stored() -> None:
    workspace_id, monitor_id = await _monitor("disabled-stored@example.com")
    disabled = await _channel(
        workspace_id,
        name="Quiet",
        enabled=False,
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    enabled = await _channel(
        workspace_id,
        name="Loud",
        channel_type="webhook",
        config=_WEBHOOK,
        created_at=datetime(2026, 1, 3, tzinfo=UTC),
    )
    await _replace(workspace_id, monitor_id, [enabled, disabled])
    assert await _ids(workspace_id, monitor_id) == [disabled, enabled]
    assert (await _monitor_row(monitor_id))["channels_customized"] is True

    async with session_factory() as session:
        quiet = await session.get(Channel, disabled)
        loud = await session.get(Channel, enabled)
        assert quiet is not None and quiet.enabled is False
        assert loud is not None and loud.enabled is True


async def test_deleting_a_channel_removes_membership_and_leaves_customized() -> None:
    workspace_id, monitor_id = await _monitor("delete-channel@example.com")
    first = await _channel(
        workspace_id,
        name="First",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    second = await _channel(
        workspace_id,
        name="Second",
        channel_type="webhook",
        config=_WEBHOOK,
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    await _replace(workspace_id, monitor_id, [second, first])
    assert await _ids(workspace_id, monitor_id) == [first, second]

    async with session_factory() as session:
        await delete_channel(session, workspace_id, first)
        await session.commit()
    assert [row["channel_id"] for row in await _memberships(monitor_id)] == [second]
    assert await _ids(workspace_id, monitor_id) == [second]
    assert (await _monitor_row(monitor_id))["channels_customized"] is True

    async with session_factory() as session:
        await delete_channel(session, workspace_id, second)
        await session.commit()
    assert await _memberships(monitor_id) == []
    assert await _ids(workspace_id, monitor_id) == []
    row = await _monitor_row(monitor_id)
    assert row["channels_customized"] is True
    assert row["status"] == "new"
    assert await _event_count(monitor_id) == 0
