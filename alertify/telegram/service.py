"""Confirm a Telegram chat and store it as a channel on one project.

Flushes and does not commit. The connect token is not logged.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.channels.errors import InvalidChannel
from alertify.config import settings
from alertify.db.models.delivery import Channel
from alertify.db.models.enums import AlertMode, ChannelType
from alertify.db.models.monitoring import Monitor, MonitorChannel, Project
from alertify.notifications.channels.telegram import connected_config
from alertify.notifications.errors import DeliveryError
from alertify.plans import ChannelAllowance, enforce_plan
from alertify.telegram.errors import (
    TelegramLinkExpired,
    TelegramNotConfigured,
    TelegramProjectMissing,
)
from alertify.telegram.token import TelegramConnectToken, read_connect_token

_NAME_MAX = 200


def bot_username() -> str:
    """The public username without ``@``. Empty token or username is unconfigured."""
    username = settings.telegram_bot_username.strip().lstrip("@")
    if not username or not settings.telegram_bot_token.strip():
        raise TelegramNotConfigured
    return username


def pending_chat(token: str, *, consume: bool = True) -> TelegramConnectToken:
    """The chat named by a connect link. A bad or expired token raises.

    Connect consumes the nonce. A preview passes ``consume=False`` so the
    same link can still be confirmed.
    """
    claims = read_connect_token(token, secret=settings.auth_secret, consume=consume)
    if claims is None:
        raise TelegramLinkExpired
    return claims


async def connect_channel(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    token: str,
    project_id: uuid.UUID,
    name: str | None,
) -> Channel:
    """Create an enabled telegram channel for this project and attach it.

    A bad token, a project outside this workspace, a rejected name, or a plan
    that does not allow telegram stores nothing. Monitors in this project
    whose set was already customized gain the new channel. Other projects
    are left alone. ``channels_customized`` is not changed.
    """
    claims = pending_chat(token)
    if await _project_in_workspace(session, workspace_id, project_id) is None:
        raise TelegramProjectMissing
    channel_name = _require_name(claims.chat_title if name is None else name)
    try:
        stored = connected_config(
            chat_id=claims.chat_id,
            chat_title=claims.chat_title,
            chat_type=claims.chat_type,
            project_id=str(project_id),
            message_thread_id=claims.message_thread_id,
        )
    except DeliveryError as exc:
        raise TelegramLinkExpired from exc
    await enforce_plan(session, workspace_id, ChannelAllowance(ChannelType.TELEGRAM.value))
    channel = Channel(
        workspace_id=workspace_id,
        name=channel_name,
        type=ChannelType.TELEGRAM.value,
        config=stored,
        enabled=True,
        alert_mode=AlertMode.DOWN_AND_RECOVERY.value,
    )
    session.add(channel)
    await session.flush()
    await session.refresh(channel)
    await _attach_customized_monitors(session, workspace_id, project_id, channel.id)
    await session.flush()
    return channel


def _require_name(name: object) -> str:
    if not isinstance(name, str):
        raise InvalidChannel("Name must be a string.")
    trimmed = name.strip()
    if not trimmed or len(trimmed) > _NAME_MAX:
        raise InvalidChannel("Name must be between 1 and 200 characters.")
    return trimmed


async def _project_in_workspace(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> uuid.UUID | None:
    return await session.scalar(
        select(Project.id).where(
            Project.id == project_id,
            Project.workspace_id == workspace_id,
        )
    )


async def _attach_customized_monitors(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    channel_id: uuid.UUID,
) -> None:
    monitors = list(
        await session.scalars(
            select(Monitor).where(
                Monitor.workspace_id == workspace_id,
                Monitor.project_id == project_id,
                Monitor.channels_customized.is_(True),
            )
        )
    )
    if not monitors:
        return
    monitor_ids = [monitor.id for monitor in monitors]
    already = set(
        await session.scalars(
            select(MonitorChannel.monitor_id).where(
                MonitorChannel.workspace_id == workspace_id,
                MonitorChannel.channel_id == channel_id,
                MonitorChannel.monitor_id.in_(monitor_ids),
            )
        )
    )
    for monitor_id in monitor_ids:
        if monitor_id in already:
            continue
        session.add(
            MonitorChannel(
                workspace_id=workspace_id,
                monitor_id=monitor_id,
                channel_id=channel_id,
            )
        )
