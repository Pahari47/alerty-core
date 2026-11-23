"""Notification groups. A group is a bundle, not a send target."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from httpx import AsyncClient
from sqlalchemy import func, select

from alertify.db.models.delivery import Channel, Event, Notification
from alertify.db.models.monitoring import (
    ChannelGroup,
    ChannelGroupChannel,
    Monitor,
    MonitorChannel,
    MonitorChannelGroup,
)
from alertify.db.session import session_factory
from alertify.monitors.status import mark_monitor_down, mark_succeeded
from alertify.notifications import enqueue_one
from tests.conftest import _open_client, confirm_signup

UTC = timezone.utc
_PASSWORD = "correct-horse"
_INTERVAL = {"type": "interval", "every": 30, "unit": "minutes"}
_NOW = datetime(2026, 3, 13, 15, 0, tzinfo=UTC)
_LATER = datetime(2026, 3, 13, 16, 0, tzinfo=UTC)
_EMAIL = {"to": "ada@example.com"}
_SLACK = {"webhook_url": "https://hooks.slack.com/services/T00/B00/secret"}
_WEBHOOK = {"url": "https://ops.example.com/hooks/alertify"}
_KEYS = {"id", "name", "channel_ids", "created_at", "updated_at"}
_READ_ONLY = "This API key is read-only."


def _monitor_body(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "Nightly backup",
        "grace_period_seconds": 300,
        "schedule": _INTERVAL,
    }
    payload.update(overrides)
    return payload


async def _signup(
    client: AsyncClient,
    *,
    name: str = "Ada",
    email: str = "ada@example.com",
) -> None:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": name, "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    await confirm_signup(client, email)


async def _count(model: type) -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def _set_channel_created_at(channel_id: str, when: datetime) -> None:
    async with session_factory() as session:
        channel = await session.get(Channel, uuid.UUID(channel_id))
        assert channel is not None
        channel.created_at = when
        await session.commit()


async def _create_channel(
    client: AsyncClient,
    name: str,
    channel_type: str,
    config: dict[str, str],
    *,
    created_at: datetime | None = None,
) -> str:
    response = await client.post(
        "/v1/channels",
        json={"name": name, "type": channel_type, "config": config},
    )
    assert response.status_code == 201, name
    channel_id = response.json()["id"]
    assert isinstance(channel_id, str)
    if created_at is not None:
        await _set_channel_created_at(channel_id, created_at)
    return channel_id


async def _create_monitor(client: AsyncClient, name: str = "Nightly backup") -> str:
    response = await client.post("/v1/monitors", json=_monitor_body(name=name))
    assert response.status_code == 201
    monitor_id = response.json()["id"]
    assert isinstance(monitor_id, str)
    assert response.json()["group_ids"] == []
    assert response.json()["channel_ids"] == []
    assert response.json()["channels_customized"] is False
    return monitor_id


async def _mark_down(monitor_id: str, now: datetime) -> None:
    async with session_factory() as session:
        monitor = await session.get(Monitor, uuid.UUID(monitor_id))
        assert monitor is not None
        await mark_monitor_down(session, monitor, now)
        await session.commit()


async def _recover(monitor_id: str, now: datetime) -> None:
    async with session_factory() as session:
        monitor = await session.get(Monitor, uuid.UUID(monitor_id))
        assert monitor is not None
        await mark_succeeded(session, monitor, now)
        await session.commit()


async def _enqueue(now: datetime) -> tuple[uuid.UUID, uuid.UUID]:
    async with session_factory() as session:
        event = await enqueue_one(session, now)
        assert event is not None
        event_id = event.id
        monitor_id = event.monitor_id
        await session.commit()
        return event_id, monitor_id


async def _notified(event_id: uuid.UUID) -> list[uuid.UUID]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Notification.channel_id).where(Notification.event_id == event_id)
            )
        ).all()
        return list(rows)


async def _notification_ids(event_id: uuid.UUID) -> set[uuid.UUID]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(Notification.id).where(Notification.event_id == event_id)
            )
        ).all()
        return set(rows)


async def _processed_at(event_id: uuid.UUID) -> datetime | None:
    async with session_factory() as session:
        event = await session.get(Event, event_id)
        assert event is not None
        return event.processed_at


async def _membership_count(model: type, monitor_id: str) -> int:
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(model)
            .where(model.monitor_id == uuid.UUID(monitor_id))  # type: ignore[attr-defined]
        )
        return int(count or 0)


async def test_group_alerts_both_channels_and_skips_the_third(client: AsyncClient) -> None:
    await _signup(client, email="groups-alert@example.com")
    email_id = await _create_channel(
        client,
        "Mail",
        "email",
        _EMAIL,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    slack_id = await _create_channel(
        client,
        "Slack",
        "slack",
        _SLACK,
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    webhook_id = await _create_channel(
        client,
        "Hook",
        "webhook",
        _WEBHOOK,
        created_at=datetime(2026, 3, 1, tzinfo=UTC),
    )
    created = await client.post(
        "/v1/channel-groups",
        json={"name": "  production  ", "channel_ids": [slack_id, email_id]},
    )
    assert created.status_code == 201
    group = created.json()
    assert set(group) == _KEYS
    assert group["name"] == "production"
    assert group["channel_ids"] == [email_id, slack_id]
    group_id = group["id"]

    monitor_id = await _create_monitor(client)
    attached = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": [group_id]},
    )
    assert attached.status_code == 200
    body = attached.json()
    assert body["group_ids"] == [group_id]
    assert body["channel_ids"] == []
    assert body["channels_customized"] is True
    assert await _membership_count(MonitorChannel, monitor_id) == 0
    assert await _membership_count(MonitorChannelGroup, monitor_id) == 1

    await _mark_down(monitor_id, _NOW)
    down_id, down_monitor = await _enqueue(_NOW)
    assert down_monitor == uuid.UUID(monitor_id)
    down_channels = _as_set(await _notified(down_id))
    assert down_channels == {uuid.UUID(email_id), uuid.UUID(slack_id)}
    assert uuid.UUID(webhook_id) not in down_channels
    assert len(await _notified(down_id)) == 2
    assert await _processed_at(down_id) is None

    await _recover(monitor_id, _LATER)
    recovered_id, recovered_monitor = await _enqueue(_LATER)
    assert recovered_monitor == uuid.UUID(monitor_id)
    recovered_channels = _as_set(await _notified(recovered_id))
    assert recovered_channels == {uuid.UUID(email_id), uuid.UUID(slack_id)}
    assert uuid.UUID(webhook_id) not in recovered_channels
    assert len(await _notified(recovered_id)) == 2
    assert (await _notification_ids(down_id)).isdisjoint(await _notification_ids(recovered_id))
    assert await _count(Notification) == 4

    fetched = await client.get(f"/v1/monitors/{monitor_id}")
    assert fetched.json()["channel_ids"] == []
    assert fetched.json()["group_ids"] == [group_id]
    assert fetched.json()["channels_customized"] is True


async def test_second_monitor_keeps_its_own_channel_set(client: AsyncClient) -> None:
    await _signup(client, email="groups-second@example.com")
    email_id = await _create_channel(client, "Mail", "email", _EMAIL)
    slack_id = await _create_channel(client, "Slack", "slack", _SLACK)
    webhook_id = await _create_channel(client, "Hook", "webhook", _WEBHOOK)
    group = await client.post(
        "/v1/channel-groups",
        json={"name": "production", "channel_ids": [email_id, slack_id]},
    )
    assert group.status_code == 201
    group_id = group.json()["id"]
    first_id = await _create_monitor(client, "First")
    attached = await client.put(
        f"/v1/monitors/{first_id}/groups",
        json={"group_ids": [group_id]},
    )
    assert attached.status_code == 200
    second_id = await _create_monitor(client, "Second")
    replaced = await client.put(
        f"/v1/monitors/{second_id}/channels",
        json={"channel_ids": [webhook_id]},
    )
    assert replaced.status_code == 200
    assert replaced.json()["channel_ids"] == [webhook_id]
    assert replaced.json()["group_ids"] == []
    assert replaced.json()["channels_customized"] is True

    await _mark_down(second_id, _NOW)
    event_id, event_monitor = await _enqueue(_NOW)
    assert event_monitor == uuid.UUID(second_id)
    assert await _notified(event_id) == [uuid.UUID(webhook_id)]
    first = await client.get(f"/v1/monitors/{first_id}")
    assert first.json()["channel_ids"] == []
    assert first.json()["group_ids"] == [group_id]


async def test_removing_slack_from_the_group_drops_it_from_the_next_alert(
    client: AsyncClient,
) -> None:
    await _signup(client, email="groups-remove-slack@example.com")
    email_id = await _create_channel(client, "Mail", "email", _EMAIL)
    slack_id = await _create_channel(client, "Slack", "slack", _SLACK)
    group = await client.post(
        "/v1/channel-groups",
        json={"name": "production", "channel_ids": [email_id, slack_id]},
    )
    assert group.status_code == 201
    group_id = group.json()["id"]
    monitor_id = await _create_monitor(client)
    attached = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": [group_id]},
    )
    assert attached.status_code == 200

    await _mark_down(monitor_id, _NOW)
    down_id, _down_monitor = await _enqueue(_NOW)
    assert _as_set(await _notified(down_id)) == {uuid.UUID(email_id), uuid.UUID(slack_id)}

    saved = await client.patch(
        f"/v1/channel-groups/{group_id}",
        json={"channel_ids": [email_id]},
    )
    assert saved.status_code == 200
    assert saved.json()["channel_ids"] == [email_id]
    assert saved.json()["name"] == "production"

    await _recover(monitor_id, _LATER)
    recovered_id, recovered_monitor = await _enqueue(_LATER)
    assert recovered_monitor == uuid.UUID(monitor_id)
    assert await _notified(recovered_id) == [uuid.UUID(email_id)]


async def test_stored_channel_stays_when_the_group_is_removed(client: AsyncClient) -> None:
    await _signup(client, email="groups-stored@example.com")
    email_id = await _create_channel(
        client,
        "Mail",
        "email",
        _EMAIL,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    slack_id = await _create_channel(
        client,
        "Slack",
        "slack",
        _SLACK,
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    webhook_id = await _create_channel(
        client,
        "Hook",
        "webhook",
        _WEBHOOK,
        created_at=datetime(2026, 3, 1, tzinfo=UTC),
    )
    group = await client.post(
        "/v1/channel-groups",
        json={"name": "production", "channel_ids": [slack_id, email_id]},
    )
    assert group.status_code == 201
    group_id = group.json()["id"]
    monitor_id = await _create_monitor(client)
    stored = await client.put(
        f"/v1/monitors/{monitor_id}/channels",
        json={"channel_ids": [email_id]},
    )
    assert stored.status_code == 200
    attached = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": [group_id]},
    )
    assert attached.status_code == 200
    assert attached.json()["channel_ids"] == [email_id]
    assert attached.json()["group_ids"] == [group_id]
    assert attached.json()["channels_customized"] is True
    assert await _membership_count(MonitorChannel, monitor_id) == 1

    await _mark_down(monitor_id, _NOW)
    down_id, _down_monitor = await _enqueue(_NOW)
    assert _as_set(await _notified(down_id)) == {uuid.UUID(email_id), uuid.UUID(slack_id)}
    assert len(await _notified(down_id)) == 2

    detached = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": []},
    )
    assert detached.status_code == 200
    assert detached.json()["group_ids"] == []
    assert detached.json()["channel_ids"] == [email_id]
    assert detached.json()["channels_customized"] is True

    await _recover(monitor_id, _LATER)
    recovered_id, recovered_monitor = await _enqueue(_LATER)
    assert recovered_monitor == uuid.UUID(monitor_id)
    assert await _notified(recovered_id) == [uuid.UUID(email_id)]
    assert uuid.UUID(slack_id) not in await _notified(recovered_id)
    assert uuid.UUID(webhook_id) not in await _notified(recovered_id)


async def test_empty_group_adds_nothing(client: AsyncClient) -> None:
    await _signup(client, email="groups-empty@example.com")
    email_id = await _create_channel(client, "Mail", "email", _EMAIL)
    assert await _count(ChannelGroup) == 0
    rejected = await client.post(
        "/v1/channel-groups",
        json={"name": "production", "channel_ids": []},
    )
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "A group must include at least one channel."}
    assert isinstance(rejected.json()["detail"], str)
    assert await _count(ChannelGroup) == 0

    created = await client.post(
        "/v1/channel-groups",
        json={"name": "production", "channel_ids": [email_id]},
    )
    assert created.status_code == 201
    group_id = created.json()["id"]
    cleared = await client.patch(
        f"/v1/channel-groups/{group_id}",
        json={"channel_ids": []},
    )
    assert cleared.status_code == 200
    assert cleared.json()["name"] == "production"
    assert cleared.json()["channel_ids"] == []
    listed = await client.get("/v1/channel-groups")
    assert listed.status_code == 200
    assert listed.json()[0]["channel_ids"] == []

    monitor_id = await _create_monitor(client)
    attached = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": [group_id]},
    )
    assert attached.status_code == 200
    assert attached.json()["channels_customized"] is True
    assert attached.json()["channel_ids"] == []
    assert attached.json()["group_ids"] == [group_id]
    assert await _membership_count(MonitorChannel, monitor_id) == 0

    await _mark_down(monitor_id, _NOW)
    down_id, down_monitor = await _enqueue(_NOW)
    assert down_monitor == uuid.UUID(monitor_id)
    assert await _notified(down_id) == []
    assert await _processed_at(down_id) == _NOW

    detached = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": []},
    )
    assert detached.status_code == 200
    assert detached.json()["channels_customized"] is True
    assert detached.json()["channel_ids"] == []
    assert detached.json()["group_ids"] == []
    await _recover(monitor_id, _LATER)
    recovered_id, recovered_monitor = await _enqueue(_LATER)
    assert recovered_monitor == uuid.UUID(monitor_id)
    assert await _notified(recovered_id) == []
    assert await _processed_at(recovered_id) == _LATER


async def test_duplicate_unknown_other_workspace_and_read_only(client: AsyncClient) -> None:
    await _signup(client, email="groups-rules@example.com")
    email_id = await _create_channel(client, "Mail", "email", _EMAIL)
    blank = await client.post(
        "/v1/channel-groups",
        json={"name": "   ", "channel_ids": [email_id]},
    )
    missing_name = await client.post(
        "/v1/channel-groups",
        json={"name": None, "channel_ids": [email_id]},
    )
    missing_ids = await client.post("/v1/channel-groups", json={"name": "production"})
    too_long = await client.post(
        "/v1/channel-groups",
        json={"name": "n" * 201, "channel_ids": [email_id]},
    )
    for response in (blank, missing_name, missing_ids, too_long):
        assert response.status_code == 422
    assert await _count(ChannelGroup) == 0

    unknown = await client.post(
        "/v1/channel-groups",
        json={"name": "ghost", "channel_ids": [str(uuid.uuid4())]},
    )
    assert unknown.status_code == 400
    assert unknown.json() == {"detail": "Channel is not in this workspace."}
    duplicate_ids = await client.post(
        "/v1/channel-groups",
        json={"name": "ghost", "channel_ids": [email_id, email_id]},
    )
    assert duplicate_ids.status_code == 400
    assert duplicate_ids.json() == {"detail": "Channel ids must be unique."}
    assert await _count(ChannelGroup) == 0
    assert await _count(ChannelGroupChannel) == 0

    created = await client.post(
        "/v1/channel-groups",
        json={"name": "production", "channel_ids": [email_id]},
    )
    assert created.status_code == 201
    group_id = created.json()["id"]
    again = await client.post(
        "/v1/channel-groups",
        json={"name": " production ", "channel_ids": [email_id]},
    )
    assert again.status_code == 400
    assert again.json() == {"detail": "Group name is already used."}
    assert await _count(ChannelGroup) == 1

    stolen = await client.patch(
        f"/v1/channel-groups/{group_id}",
        json={"name": "renamed", "channel_ids": [str(uuid.uuid4())]},
    )
    assert stolen.status_code == 400
    assert stolen.json() == {"detail": "Channel is not in this workspace."}
    kept = await client.get("/v1/channel-groups")
    assert kept.json()[0]["name"] == "production"
    assert kept.json()[0]["channel_ids"] == [email_id]
    assert kept.json()[0]["id"] == group_id
    null_name = await client.patch(
        f"/v1/channel-groups/{group_id}",
        json={"name": None},
    )
    assert null_name.status_code == 422
    assert (await client.get("/v1/channel-groups")).json()[0]["name"] == "production"

    async with _open_client() as other:
        await _signup(other, name="Bea", email="bea@example.com")
        foreign_channel = await other.post(
            "/v1/channels",
            json={"name": "Theirs", "type": "email", "config": {"to": "bea@example.com"}},
        )
        assert foreign_channel.status_code == 201
        foreign_group = await other.post(
            "/v1/channel-groups",
            json={"name": "production", "channel_ids": [foreign_channel.json()["id"]]},
        )
        assert foreign_group.status_code == 201
        foreign_id = foreign_group.json()["id"]
        foreign_channel_id = foreign_channel.json()["id"]

    cross_channel = await client.post(
        "/v1/channel-groups",
        json={"name": "other-channel", "channel_ids": [foreign_channel_id]},
    )
    assert cross_channel.status_code == 400
    assert cross_channel.json() == {"detail": "Channel is not in this workspace."}
    assert await _count(ChannelGroup) == 2
    patched = await client.patch(f"/v1/channel-groups/{foreign_id}", json={"name": "Stolen"})
    deleted = await client.delete(f"/v1/channel-groups/{foreign_id}")
    for response in (patched, deleted):
        assert response.status_code == 404
        assert response.json() == {"detail": "Channel group not found"}
    assert await _count(ChannelGroup) == 2

    monitor_id = await _create_monitor(client)
    missing_monitor = await client.put(
        f"/v1/monitors/{uuid.uuid4()}/groups",
        json={"group_ids": [group_id]},
    )
    assert missing_monitor.status_code == 404
    assert missing_monitor.json() == {"detail": "Monitor not found"}
    foreign_attach = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": [foreign_id]},
    )
    assert foreign_attach.status_code == 400
    assert foreign_attach.json() == {"detail": "Group is not in this workspace."}
    duplicate_groups = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": [group_id, group_id]},
    )
    assert duplicate_groups.status_code == 400
    assert duplicate_groups.json() == {"detail": "Group ids must be unique."}
    untouched = await client.get(f"/v1/monitors/{monitor_id}")
    assert untouched.json()["group_ids"] == []
    assert untouched.json()["channels_customized"] is False
    assert untouched.json()["channel_ids"] == []

    attached = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": [group_id]},
    )
    assert attached.status_code == 200
    assert attached.json()["group_ids"] == [group_id]
    key = await client.post("/v1/api-keys", json={"name": "Reader", "access": "read"})
    assert key.status_code == 201
    headers = {"Authorization": f"Bearer {key.json()['key']}"}
    before_groups = await _count(ChannelGroup)
    before_links = await _count(MonitorChannelGroup)
    async with _open_client() as bearer:
        listed = await bearer.get("/v1/channel-groups", headers=headers)
        assert listed.status_code == 200
        assert [row["id"] for row in listed.json()] == [group_id]
        assert listed.json()[0]["channel_ids"] == [email_id]
        fetched = await bearer.get(f"/v1/monitors/{monitor_id}", headers=headers)
        assert fetched.status_code == 200
        assert fetched.json()["group_ids"] == [group_id]
        assert "ping_url" not in fetched.json()
        assert "ping_token" not in fetched.json()
        created_denied = await bearer.post(
            "/v1/channel-groups",
            headers=headers,
            json={"name": "Nope", "channel_ids": [email_id]},
        )
        replaced_denied = await bearer.put(
            f"/v1/monitors/{monitor_id}/groups",
            headers=headers,
            json={"group_ids": []},
        )
        for response in (created_denied, replaced_denied):
            assert response.status_code == 403
            assert response.json() == {"detail": _READ_ONLY}
    assert await _count(ChannelGroup) == before_groups
    assert await _count(MonitorChannelGroup) == before_links
    still = await client.get(f"/v1/monitors/{monitor_id}")
    assert still.json()["group_ids"] == [group_id]
    assert still.json()["channels_customized"] is True
    assert still.json()["channel_ids"] == []
    assert (await client.get("/v1/channel-groups")).json()[0]["name"] == "production"


async def test_clone_copies_groups_without_copying_members_into_channels(
    client: AsyncClient,
) -> None:
    await _signup(client, email="groups-clone@example.com")
    email_id = await _create_channel(
        client,
        "Mail",
        "email",
        _EMAIL,
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    slack_id = await _create_channel(
        client,
        "Slack",
        "slack",
        _SLACK,
        created_at=datetime(2026, 2, 2, tzinfo=UTC),
    )
    webhook_id = await _create_channel(
        client,
        "Hook",
        "webhook",
        _WEBHOOK,
        created_at=datetime(2026, 3, 2, tzinfo=UTC),
    )
    alpha = await client.post(
        "/v1/channel-groups",
        json={"name": "alpha", "channel_ids": [slack_id, email_id]},
    )
    zeta = await client.post(
        "/v1/channel-groups",
        json={"name": "zeta", "channel_ids": [webhook_id]},
    )
    assert alpha.status_code == 201
    assert zeta.status_code == 201
    alpha_id = alpha.json()["id"]
    zeta_id = zeta.json()["id"]
    listed = await client.get("/v1/channel-groups")
    assert [row["name"] for row in listed.json()] == ["alpha", "zeta"]
    assert listed.json()[0]["channel_ids"] == [email_id, slack_id]

    monitor_id = await _create_monitor(client, "Grouped")
    ignored = await client.post(
        "/v1/monitors",
        json=_monitor_body(name="Ignored groups", group_ids=[alpha_id]),
    )
    assert ignored.status_code == 201
    assert ignored.json()["group_ids"] == []
    assert ignored.json()["channels_customized"] is False

    attached = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": [zeta_id, alpha_id]},
    )
    assert attached.status_code == 200
    assert attached.json()["group_ids"] == [alpha_id, zeta_id]
    assert attached.json()["channel_ids"] == []
    assert attached.json()["channels_customized"] is True
    listed_monitors = await client.get("/v1/monitors")
    grouped = next(row for row in listed_monitors.json() if row["id"] == monitor_id)
    assert grouped["group_ids"] == [alpha_id, zeta_id]
    renamed = await client.patch(f"/v1/monitors/{monitor_id}", json={"name": "Grouped"})
    assert renamed.status_code == 200
    assert renamed.json()["group_ids"] == [alpha_id, zeta_id]
    paused = await client.post(f"/v1/monitors/{monitor_id}/pause")
    assert paused.status_code == 200
    assert paused.json()["group_ids"] == [alpha_id, zeta_id]
    resumed = await client.post(f"/v1/monitors/{monitor_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["group_ids"] == [alpha_id, zeta_id]

    before = (await client.get(f"/v1/monitors/{monitor_id}")).json()
    cloned = await client.post(f"/v1/monitors/{monitor_id}/clone")
    assert cloned.status_code == 201
    copy = cloned.json()
    assert copy["name"] == "Copy of Grouped"
    assert copy["group_ids"] == [alpha_id, zeta_id]
    assert copy["channel_ids"] == []
    assert copy["channels_customized"] is True
    assert copy["id"] != monitor_id
    assert await _membership_count(MonitorChannel, copy["id"]) == 0
    assert await _membership_count(MonitorChannelGroup, copy["id"]) == 2
    assert (await client.get(f"/v1/monitors/{monitor_id}")).json() == before

    explicit_id = await _create_monitor(client, "Explicit")
    stored = await client.put(
        f"/v1/monitors/{explicit_id}/channels",
        json={"channel_ids": [webhook_id]},
    )
    assert stored.status_code == 200
    both = await client.put(
        f"/v1/monitors/{explicit_id}/groups",
        json={"group_ids": [alpha_id]},
    )
    assert both.status_code == 200
    assert both.json()["channel_ids"] == [webhook_id]
    assert both.json()["group_ids"] == [alpha_id]
    explicit_before = (await client.get(f"/v1/monitors/{explicit_id}")).json()
    cloned_explicit = await client.post(f"/v1/monitors/{explicit_id}/clone")
    assert cloned_explicit.status_code == 201
    explicit_copy = cloned_explicit.json()
    assert explicit_copy["channel_ids"] == [webhook_id]
    assert explicit_copy["group_ids"] == [alpha_id]
    assert explicit_copy["channels_customized"] is True
    assert email_id not in explicit_copy["channel_ids"]
    assert slack_id not in explicit_copy["channel_ids"]
    assert await _membership_count(MonitorChannel, explicit_copy["id"]) == 1
    assert (await client.get(f"/v1/monitors/{explicit_id}")).json() == explicit_before


async def test_delete_group_keeps_channels_and_the_explicit_set(client: AsyncClient) -> None:
    await _signup(client, email="groups-delete@example.com")
    email_id = await _create_channel(client, "Mail", "email", _EMAIL)
    slack_id = await _create_channel(client, "Slack", "slack", _SLACK)
    group = await client.post(
        "/v1/channel-groups",
        json={"name": "production", "channel_ids": [email_id, slack_id]},
    )
    assert group.status_code == 201
    group_id = group.json()["id"]
    monitor_id = await _create_monitor(client)
    stored = await client.put(
        f"/v1/monitors/{monitor_id}/channels",
        json={"channel_ids": [email_id]},
    )
    assert stored.status_code == 200
    attached = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": [group_id]},
    )
    assert attached.status_code == 200

    deleted = await client.delete(f"/v1/channel-groups/{group_id}")
    assert deleted.status_code == 204
    assert deleted.content == b""
    assert await _count(ChannelGroup) == 0
    assert await _count(ChannelGroupChannel) == 0
    assert await _count(MonitorChannelGroup) == 0
    assert await _count(MonitorChannel) == 1
    fetched = await client.get(f"/v1/monitors/{monitor_id}")
    assert fetched.json()["channel_ids"] == [email_id]
    assert fetched.json()["group_ids"] == []
    assert fetched.json()["channels_customized"] is True
    channels = await client.get("/v1/channels")
    default_email = next(row["id"] for row in channels.json() if row["name"] == "Email")
    assert {row["id"] for row in channels.json()} == {email_id, slack_id, default_email}

    await _mark_down(monitor_id, _NOW)
    event_id, event_monitor = await _enqueue(_NOW)
    assert event_monitor == uuid.UUID(monitor_id)
    assert await _notified(event_id) == [uuid.UUID(email_id)]


async def test_disabled_group_channel_is_skipped(client: AsyncClient) -> None:
    await _signup(client, email="groups-disabled@example.com")
    email_id = await _create_channel(client, "Mail", "email", _EMAIL)
    slack_id = await _create_channel(client, "Slack", "slack", _SLACK)
    disabled = await client.patch(f"/v1/channels/{slack_id}", json={"enabled": False})
    assert disabled.status_code == 200
    group = await client.post(
        "/v1/channel-groups",
        json={"name": "production", "channel_ids": [email_id, slack_id]},
    )
    assert group.status_code == 201
    monitor_id = await _create_monitor(client)
    attached = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": [group.json()["id"]]},
    )
    assert attached.status_code == 200
    await _mark_down(monitor_id, _NOW)
    event_id, _monitor = await _enqueue(_NOW)
    assert await _notified(event_id) == [uuid.UUID(email_id)]


async def test_channel_replace_leaves_groups_in_place(client: AsyncClient) -> None:
    await _signup(client, email="groups-channels@example.com")
    email_id = await _create_channel(client, "Mail", "email", _EMAIL)
    slack_id = await _create_channel(client, "Slack", "slack", _SLACK)
    group = await client.post(
        "/v1/channel-groups",
        json={"name": "production", "channel_ids": [slack_id]},
    )
    assert group.status_code == 201
    group_id = group.json()["id"]
    monitor_id = await _create_monitor(client)
    attached = await client.put(
        f"/v1/monitors/{monitor_id}/groups",
        json={"group_ids": [group_id]},
    )
    assert attached.status_code == 200
    replaced = await client.put(
        f"/v1/monitors/{monitor_id}/channels",
        json={"channel_ids": [email_id]},
    )
    assert replaced.status_code == 200
    assert replaced.json()["channel_ids"] == [email_id]
    assert replaced.json()["group_ids"] == [group_id]
    assert replaced.json()["channels_customized"] is True


def _as_set(channel_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    return set(channel_ids)
