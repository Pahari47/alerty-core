"""Create and edit notification channels, and send one test alert.

Config is checked with the channel senders. This module does not log config,
tokens, or webhook URLs. Database functions flush and do not commit.
"""

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.channels.errors import ChannelNotFound, InvalidChannel
from alertify.db.models.delivery import Channel
from alertify.db.models.enums import AlertMode, ChannelType
from alertify.discord import (
    DiscordNotConfigured,
    DiscordNotInServer,
    resolve_stored_config,
)
from alertify.discord.client import DiscordClient, default_discord_client
from alertify.notifications.channels import (
    apprise,
    discord,
    email,
    msteams,
    ntfy,
    pagerduty,
    slack,
    telegram,
    webhook,
)
from alertify.notifications.errors import DeliveryError
from alertify.notifications.transport import Transport, default_transport
from alertify.plans import ChannelAllowance, enforce_plan
from alertify.slack import resolve_stored_config as resolve_slack_config

_NAME_MAX = 200
_TEST_TEXT = "Alerty test alert."

ChannelSender = Callable[[Channel], Awaitable[None]]


class _UnsetType:
    pass


_UNSET = _UnsetType()

_CONFIG = {
    ChannelType.EMAIL.value: email.stored_config,
    ChannelType.TELEGRAM.value: telegram.stored_config,
    ChannelType.WEBHOOK.value: webhook.stored_config,
    ChannelType.NTFY.value: ntfy.stored_config,
    ChannelType.PAGERDUTY.value: pagerduty.stored_config,
    ChannelType.MSTEAMS.value: msteams.stored_config,
    ChannelType.APPRISE.value: apprise.stored_config,
}

_SENDERS = {
    ChannelType.EMAIL.value: email.send,
    ChannelType.SLACK.value: slack.send,
    ChannelType.TELEGRAM.value: telegram.send,
    ChannelType.WEBHOOK.value: webhook.send,
    ChannelType.DISCORD.value: discord.send,
    ChannelType.NTFY.value: ntfy.send,
    ChannelType.PAGERDUTY.value: pagerduty.send,
    ChannelType.MSTEAMS.value: msteams.send,
    ChannelType.APPRISE.value: apprise.send,
}


class _TestAlert:
    """The fixed test sentence. Email uses it as subject and body."""

    @property
    def subject(self) -> str:
        return _TEST_TEXT

    @property
    def text(self) -> str:
        return _TEST_TEXT

    @property
    def kind(self) -> str:
        return "test"

    @property
    def dedup_key(self) -> None:
        return None

    @property
    def monitor_name(self) -> str:
        return ""

    @property
    def project_name(self) -> None:
        return None

    @property
    def monitor_url(self) -> None:
        return None

    @property
    def down_for(self) -> None:
        return None

    @property
    def body(self) -> None:
        return None

    @property
    def description(self) -> None:
        return None

    @property
    def occurred_stamp(self) -> str:
        return ""

    def webhook_body(self) -> dict[str, str]:
        return {"event": "channel.test", "message": _TEST_TEXT}


async def create_channel(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    name: str,
    type: str,
    config: object,
    enabled: bool = True,
    alert_mode: str = AlertMode.DOWN_AND_RECOVERY.value,
    discord_client: DiscordClient | None = None,
) -> Channel:
    """Insert a channel. ``enabled`` defaults to true. Type cannot be changed later.

    ``alert_mode`` defaults to down and recovery. The workspace plan must allow
    ``type``. Updates and sends do not recheck the plan.
    """
    cleaned_name = _require_name(name)
    cleaned_type, stored = await _require_config(
        session,
        workspace_id,
        type,
        config,
        discord_client,
    )
    cleaned_enabled = _require_enabled(enabled)
    cleaned_mode = _require_alert_mode(alert_mode)
    await enforce_plan(session, workspace_id, ChannelAllowance(cleaned_type))
    channel = Channel(
        workspace_id=workspace_id,
        name=cleaned_name,
        type=cleaned_type,
        config=stored,
        enabled=cleaned_enabled,
        alert_mode=cleaned_mode,
    )
    session.add(channel)
    await session.flush()
    await session.refresh(channel)
    return channel


async def list_channels(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> list[Channel]:
    """List this workspace's channels, newest first."""
    statement = (
        select(Channel)
        .where(Channel.workspace_id == workspace_id)
        .order_by(Channel.created_at.desc(), Channel.id.desc())
    )
    return list(await session.scalars(statement))


async def update_channel(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    channel_id: uuid.UUID,
    *,
    name: object = _UNSET,
    config: object = _UNSET,
    enabled: object = _UNSET,
    channel_type: object = _UNSET,
    alert_mode: object = _UNSET,
    discord_client: DiscordClient | None = None,
) -> Channel:
    """Change name, config, enabled, or alert mode. A different type is rejected.

    Omitted fields stay as they are. Config is replaced, not merged.
    """
    channel = await get_channel(session, workspace_id, channel_id)
    if channel_type is not _UNSET and channel_type != channel.type:
        raise InvalidChannel("Channel type cannot be changed.")
    new_name = _UNSET if name is _UNSET else _require_name(name)
    new_config: object = _UNSET
    if config is not _UNSET:
        new_config = (
            await _require_config(
                session,
                workspace_id,
                channel.type,
                config,
                discord_client,
            )
        )[1]
    new_enabled = _UNSET if enabled is _UNSET else _require_enabled(enabled)
    new_mode = _UNSET if alert_mode is _UNSET else _require_alert_mode(alert_mode)

    if isinstance(new_name, str):
        channel.name = new_name
    if isinstance(new_config, dict):
        channel.config = new_config
    if isinstance(new_enabled, bool):
        channel.enabled = new_enabled
    if isinstance(new_mode, str):
        channel.alert_mode = new_mode
    await session.flush()
    await session.refresh(channel)
    return channel


async def delete_channel(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> None:
    """Delete the channel. Notification and monitor channel rows cascade with it."""
    channel = await get_channel(session, workspace_id, channel_id)
    await session.delete(channel)
    await session.flush()


async def get_channel(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> Channel:
    """Return the channel in this workspace, or the same error as a missing id."""
    channel = await session.scalar(
        select(Channel).where(
            Channel.id == channel_id,
            Channel.workspace_id == workspace_id,
        )
    )
    if channel is None:
        raise ChannelNotFound
    return channel


async def send_test_alert(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    channel_id: uuid.UUID,
    sender: ChannelSender,
) -> None:
    """Deliver one test alert through ``sender``. This writes no rows.

    A disabled channel is still passed to ``sender``. A missing channel raises
    ChannelNotFound before ``sender`` is called.
    """
    channel = await get_channel(session, workspace_id, channel_id)
    await sender(channel)


async def deliver_test_alert(
    channel: Channel,
    transport: Transport | None = None,
) -> None:
    """Send ``Alerty test alert.`` with the channel's real sender.

    Uses ``transport`` when the caller supplies one, otherwise the process
    HTTP and SMTP transport. Enabled is ignored. Nothing is written.
    """
    send = _SENDERS.get(channel.type)
    if send is None:
        raise DeliveryError("Unsupported channel type", retryable=False)
    chosen = default_transport if transport is None else transport
    await send(_TestAlert(), channel, chosen)


def _require_name(name: object) -> str:
    if not isinstance(name, str):
        raise InvalidChannel("Name must be a string.")
    trimmed = name.strip()
    if not trimmed or len(trimmed) > _NAME_MAX:
        raise InvalidChannel("Name must be between 1 and 200 characters.")
    return trimmed


def _require_enabled(enabled: object) -> bool:
    if not isinstance(enabled, bool):
        raise InvalidChannel("Enabled must be a boolean.")
    return enabled


def _require_alert_mode(alert_mode: object) -> str:
    if alert_mode == AlertMode.DOWN_AND_RECOVERY.value:
        return AlertMode.DOWN_AND_RECOVERY.value
    if alert_mode == AlertMode.DOWN_ONLY.value:
        return AlertMode.DOWN_ONLY.value
    raise InvalidChannel("Invalid alert mode.")


async def _require_config(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    channel_type: object,
    config: object,
    discord_client: DiscordClient | None,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(channel_type, str) or not _known_type(channel_type):
        raise InvalidChannel("Invalid channel type")
    if channel_type == ChannelType.DISCORD.value:
        return channel_type, await _discord_config(
            session,
            workspace_id,
            config,
            discord_client,
        )
    if channel_type == ChannelType.SLACK.value:
        return channel_type, await _slack_config(session, workspace_id, config)
    try:
        stored = _CONFIG[channel_type](config)
    except DeliveryError as exc:
        raise InvalidChannel("Invalid channel config") from exc
    return channel_type, stored


def _known_type(channel_type: str) -> bool:
    return channel_type in _CONFIG or channel_type in (
        ChannelType.DISCORD.value,
        ChannelType.SLACK.value,
    )


async def _slack_config(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    config: object,
) -> dict[str, Any]:
    """Save a legacy webhook or copy an install. Names come from the install row."""
    try:
        return await resolve_slack_config(session, workspace_id, config)
    except DeliveryError as exc:
        raise InvalidChannel("Invalid channel config") from exc


async def _discord_config(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    config: object,
    discord_client: DiscordClient | None,
) -> dict[str, Any]:
    """Save a webhook or a bot channel. Discord names replace anything the client sent."""
    client = default_discord_client if discord_client is None else discord_client
    try:
        return await resolve_stored_config(session, workspace_id, config, client)
    except DeliveryError as exc:
        raise InvalidChannel("Invalid channel config") from exc
    except DiscordNotInServer as exc:
        raise InvalidChannel(str(exc)) from exc
    except DiscordNotConfigured as exc:
        raise InvalidChannel(str(exc)) from exc
    # DiscordUnavailable propagates. The route turns it into HTTP 502.
