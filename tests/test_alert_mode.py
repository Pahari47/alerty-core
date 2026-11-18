"""alert_mode is applied when notification rows are created."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select, text

from alertify.auth.service import signup
from alertify.channels import create_channel
from alertify.db.models.delivery import Event, Notification
from alertify.db.models.monitoring import Monitor
from alertify.db.session import session_factory
from alertify.monitors import create_monitor, replace_monitor_channels
from alertify.monitors.status import mark_monitor_down, mark_succeeded
from alertify.notifications import enqueue_one

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_NOW = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
_LATER = datetime(2026, 3, 13, 16, 0, tzinfo=UTC)
_SLACK = {"webhook_url": "https://hooks.slack.com/services/T00/B00/secret"}
_WEBHOOK = {"url": "https://ops.example.com/hooks/alertify"}
_DOWN_AND_RECOVERY = "down_and_recovery"
_DOWN_ONLY = "down_only"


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


async def _enqueue(now: datetime) -> uuid.UUID | None:
    async with session_factory() as session:
        event = await enqueue_one(session, now)
        if event is None:
            await session.rollback()
            return None
        event_id = event.id
        await session.commit()
        return event_id


async def _event_id(monitor_id: uuid.UUID, event_type: str) -> uuid.UUID:
    async with session_factory() as session:
        event_id = await session.scalar(
            select(Event.id).where(
                Event.monitor_id == monitor_id,
                Event.type == event_type,
            )
        )
    assert isinstance(event_id, uuid.UUID)
    return event_id


async def _notified(event_id: uuid.UUID) -> set[uuid.UUID]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Notification.channel_id).where(Notification.event_id == event_id)
            )
        ).all()
        return set(rows)


async def _processed_at(event_id: uuid.UUID) -> datetime | None:
    async with session_factory() as session:
        event = await session.get(Event, event_id)
        assert event is not None
        return event.processed_at


async def _notification_count(channel_id: uuid.UUID | None = None) -> int:
    async with session_factory() as session:
        statement = select(func.count()).select_from(Notification)
        if channel_id is not None:
            statement = statement.where(Notification.channel_id == channel_id)
        count = await session.scalar(statement)
        return int(count or 0)


async def _recover(monitor_id: uuid.UUID) -> None:
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        await mark_succeeded(session, monitor, _LATER)
        await session.commit()


async def test_selected_down_only_channel_skips_recovery() -> None:
    workspace_id, monitor_id = await _monitor("both-modes@example.com")
    async with session_factory() as session:
        quiet = await create_channel(
            session,
            workspace_id,
            name="Quiet",
            type="slack",
            config=_SLACK,
            alert_mode=_DOWN_ONLY,
        )
        both = await create_channel(
            session,
            workspace_id,
            name="Both",
            type="webhook",
            config=_WEBHOOK,
            alert_mode=_DOWN_AND_RECOVERY,
        )
        await replace_monitor_channels(
            session,
            workspace_id,
            monitor_id,
            [quiet.id, both.id],
        )
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        await mark_monitor_down(session, monitor, _NOW)
        quiet_id = quiet.id
        both_id = both.id
        await session.commit()

    down_id = await _event_id(monitor_id, "monitor.down")
    assert await _enqueue(_NOW) == down_id
    assert await _notified(down_id) == {quiet_id, both_id}
    assert await _processed_at(down_id) is None
    assert await _enqueue(_NOW) is None

    await _recover(monitor_id)
    recovered_id = await _event_id(monitor_id, "monitor.recovered")
    assert await _enqueue(_LATER) == recovered_id
    assert await _notified(recovered_id) == {both_id}
    assert await _processed_at(recovered_id) is None
    assert await _notification_count(quiet_id) == 1
    assert await _notification_count(both_id) == 2


async def test_omitted_and_default_alert_mode_receive_down_and_recovery() -> None:
    workspace_id, monitor_id = await _monitor("default-mode@example.com")
    async with session_factory() as session:
        omitted = await create_channel(
            session,
            workspace_id,
            name="Omitted",
            type="slack",
            config=_SLACK,
        )
        assert omitted.alert_mode == _DOWN_AND_RECOVERY
        legacy = (
            await session.execute(
                text(
                    """
                    INSERT INTO channels (workspace_id, name, type, config, enabled)
                    VALUES (
                        :workspace_id,
                        'Legacy',
                        'webhook',
                        CAST(:config AS jsonb),
                        true
                    )
                    RETURNING id, alert_mode
                    """
                ),
                {
                    "workspace_id": workspace_id,
                    "config": '{"url": "https://ops.example.com/hooks/alertify"}',
                },
            )
        ).one()
        assert legacy.alert_mode == _DOWN_AND_RECOVERY
        legacy_id = legacy.id
        await replace_monitor_channels(
            session,
            workspace_id,
            monitor_id,
            [omitted.id, legacy_id],
        )
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        await mark_monitor_down(session, monitor, _NOW)
        omitted_id = omitted.id
        await session.commit()

    down_id = await _event_id(monitor_id, "monitor.down")
    assert await _enqueue(_NOW) == down_id
    assert await _notified(down_id) == {omitted_id, legacy_id}

    await _recover(monitor_id)
    recovered_id = await _event_id(monitor_id, "monitor.recovered")
    assert await _enqueue(_LATER) == recovered_id
    assert await _notified(recovered_id) == {omitted_id, legacy_id}
    assert await _notification_count(omitted_id) == 2
    assert await _notification_count(legacy_id) == 2


async def test_recovery_with_only_down_only_is_processed_without_a_notification() -> None:
    workspace_id, monitor_id = await _monitor("down-only-recovery@example.com")
    async with session_factory() as session:
        quiet = await create_channel(
            session,
            workspace_id,
            name="Quiet",
            type="slack",
            config=_SLACK,
            alert_mode=_DOWN_ONLY,
        )
        spare = await create_channel(
            session,
            workspace_id,
            name="Spare",
            type="webhook",
            config=_WEBHOOK,
            alert_mode=_DOWN_AND_RECOVERY,
        )
        await replace_monitor_channels(session, workspace_id, monitor_id, [quiet.id])
        monitor = await session.get(Monitor, monitor_id)
        assert monitor is not None
        await mark_monitor_down(session, monitor, _NOW)
        quiet_id = quiet.id
        spare_id = spare.id
        await session.commit()

    down_id = await _event_id(monitor_id, "monitor.down")
    assert await _enqueue(_NOW) == down_id
    assert await _notified(down_id) == {quiet_id}

    await _recover(monitor_id)
    recovered_id = await _event_id(monitor_id, "monitor.recovered")
    assert await _enqueue(_LATER) == recovered_id
    assert await _notified(recovered_id) == set()
    assert await _processed_at(recovered_id) == _LATER
    assert await _enqueue(_LATER) is None
    assert await _notification_count() == 1
    assert await _notification_count(quiet_id) == 1
    assert await _notification_count(spare_id) == 0
