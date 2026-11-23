"""Forwarder passes. The sender is injected, so nothing leaves the process."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from alertify.auth.service import signup
from tests.conftest import disable_default_email_channel
from alertify.db.models.delivery import Channel, Event, Notification, NotificationAttempt
from alertify.db.session import session_factory
from alertify.monitors import create_monitor
from alertify.monitors.status import mark_monitor_down
from alertify.notifications import DeliveryError
from alertify.notifications.message import AlertMessage
from services.forwarder.main import run_pass

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_NOW = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
_SLACK = {"webhook_url": "https://hooks.slack.com/services/T00/B00/secret"}


async def _down(email: str) -> uuid.UUID:
    async with session_factory() as session:
        created = await signup(session, "Ada", email, _PASSWORD)
        await disable_default_email_channel(session, created.workspace.id)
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
        await mark_monitor_down(session, monitor, _NOW)
        session.add(
            Channel(
                workspace_id=created.workspace.id,
                name="Slack",
                type="slack",
                config=_SLACK,
                enabled=True,
            )
        )
        event_id = await session.scalar(
            select(Event.id).where(
                Event.monitor_id == monitor.id,
                Event.workspace_id == created.workspace.id,
                Event.type == "monitor.down",
            )
        )
        await session.commit()
    assert isinstance(event_id, uuid.UUID)
    return event_id


async def _view(event_id: uuid.UUID) -> dict[str, object]:
    async with session_factory() as session:
        event = await session.get(Event, event_id)
        assert event is not None
        notes = (
            await session.scalars(select(Notification).where(Notification.event_id == event_id))
        ).all()
        assert len(notes) == 1
        note = notes[0]
        attempts = (
            await session.scalars(
                select(NotificationAttempt)
                .where(NotificationAttempt.notification_id == note.id)
                .order_by(NotificationAttempt.attempt_number)
            )
        ).all()
        return {
            "processed_at": event.processed_at,
            "status": note.status,
            "attempt_count": note.attempt_count,
            "next_attempt_at": note.next_attempt_at,
            "sent_at": note.sent_at,
            "attempt_statuses": [item.status for item in attempts],
        }


async def test_run_pass_keeps_a_failed_send_pending_then_delivers() -> None:
    event_id = await _down("forward-retry@example.com")
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1
        assert message.monitor_name == "Nightly backup"
        assert message.text.startswith("Down: Nightly backup\nTime: ")
        assert "UTC" in message.text
        assert "hooks.slack.com" not in message.text
        if calls == 1:
            raise DeliveryError("Connection failed", retryable=True)

    assert await run_pass(_NOW, sender=sender) == 1
    assert calls == 1
    pending = await _view(event_id)
    assert pending["status"] == "pending"
    assert pending["attempt_count"] == 1
    assert pending["processed_at"] is None
    assert pending["next_attempt_at"] == _NOW + timedelta(minutes=1)
    assert pending["attempt_statuses"] == ["failed"]

    due = _NOW + timedelta(minutes=1)
    assert await run_pass(due, sender=sender) == 1
    assert calls == 2
    sent = await _view(event_id)
    assert sent["status"] == "sent"
    assert sent["sent_at"] == due
    assert sent["processed_at"] == due
    assert sent["attempt_statuses"] == ["failed", "sent"]


async def test_sent_notification_is_not_sent_on_a_later_pass() -> None:
    event_id = await _down("forward-once@example.com")
    calls = 0

    async def sender(message: AlertMessage, channel: Channel) -> None:
        nonlocal calls
        calls += 1

    assert await run_pass(_NOW, sender=sender) == 1
    assert calls == 1
    sent = await _view(event_id)
    assert sent["status"] == "sent"
    assert sent["processed_at"] == _NOW

    assert await run_pass(_NOW + timedelta(hours=1), sender=sender) == 0
    assert calls == 1
    again = await _view(event_id)
    assert again["status"] == "sent"
    assert again["attempt_count"] == 1
    assert again["processed_at"] == _NOW


async def test_unexpected_sender_error_leaves_the_pending_row() -> None:
    event_id = await _down("forward-crash@example.com")

    async def sender(message: AlertMessage, channel: Channel) -> None:
        raise RuntimeError("socket closed")

    try:
        await run_pass(_NOW, sender=sender)
    except RuntimeError as exc:
        assert str(exc) == "socket closed"
    else:
        raise AssertionError("run_pass should propagate an unexpected sender error")

    pending = await _view(event_id)
    assert pending["status"] == "pending"
    assert pending["attempt_count"] == 0
    assert pending["processed_at"] is None
    assert pending["attempt_statuses"] == []
    assert pending["next_attempt_at"] is None

    async def succeed(message: AlertMessage, channel: Channel) -> None:
        return None

    assert await run_pass(_NOW, sender=succeed) == 1
    sent = await _view(event_id)
    assert sent["status"] == "sent"
    assert sent["processed_at"] == _NOW
    assert sent["attempt_statuses"] == ["sent"]
