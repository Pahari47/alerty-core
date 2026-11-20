"""A monitor's channel set.

Until the set is replaced and no group is attached, the monitor has no rows
here and alerts every enabled channel in the workspace. Replacing stores the
ids and marks the monitor customized, including when the list is empty.
Attaching a group also marks it customized and does not copy group members
into this table. Disabled channels may be stored. This module flushes and
does not commit.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.delivery import Channel
from alertify.db.models.enums import ChannelType
from alertify.db.models.monitoring import (
    ChannelGroup,
    ChannelGroupChannel,
    Monitor,
    MonitorChannel,
    MonitorChannelGroup,
)
from alertify.monitors.errors import InvalidMonitor
from alertify.monitors.service import get_monitor


async def replace_monitor_channels(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    channel_ids: list[uuid.UUID],
) -> Monitor:
    """Replace the monitor's set and mark it customized.

    A duplicate id, or an id that is not a channel in this workspace, raises
    before any row changes. A disabled channel in this workspace is stored.
    An empty list stores an empty set. Status and events are left alone.
    """
    monitor = await get_monitor(session, workspace_id, monitor_id)
    cleaned = _require_channel_ids(channel_ids)
    await _require_workspace_channels(session, workspace_id, cleaned)

    existing = (
        await session.scalars(
            select(MonitorChannel).where(
                MonitorChannel.monitor_id == monitor.id,
                MonitorChannel.workspace_id == workspace_id,
            )
        )
    ).all()
    for row in existing:
        await session.delete(row)
    await session.flush()

    for channel_id in cleaned:
        session.add(
            MonitorChannel(
                workspace_id=workspace_id,
                monitor_id=monitor.id,
                channel_id=channel_id,
            )
        )
    monitor.channels_customized = True
    await session.flush()
    await session.refresh(monitor)
    return monitor


async def channels_for_alert(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
) -> list[Channel]:
    """Enabled channels that should receive this monitor's next alert.

    Read when the notification rows are inserted. No attached group and a set
    that was never replaced is every enabled channel in the workspace,
    including one created after the monitor, except a telegram channel whose
    ``project_id`` is set and is not this monitor's project. A monitor with
    no project does not get those chats. A telegram channel with no
    ``project_id`` stays in the set. After a replace, or when any group is
    attached, each distinct channel that is still enabled and is either
    stored on the monitor or a current member of an attached group is
    returned, including a telegram chat from another project. An empty group
    adds nothing. A disabled channel is skipped. Ordered by channel
    created_at then id.
    """
    monitor = await get_monitor(session, workspace_id, monitor_id)
    attached = await session.scalar(
        select(MonitorChannelGroup.id)
        .where(
            MonitorChannelGroup.monitor_id == monitor.id,
            MonitorChannelGroup.workspace_id == workspace_id,
        )
        .limit(1)
    )
    if not monitor.channels_customized and attached is None:
        statement = select(Channel).where(
            Channel.workspace_id == workspace_id,
            Channel.enabled.is_(True),
            _included_in_default_set(monitor),
        )
    else:
        stored_ids = select(MonitorChannel.channel_id).where(
            MonitorChannel.monitor_id == monitor.id,
            MonitorChannel.workspace_id == workspace_id,
        )
        member_ids = (
            select(ChannelGroupChannel.channel_id)
            .join(
                MonitorChannelGroup,
                MonitorChannelGroup.group_id == ChannelGroupChannel.group_id,
            )
            .join(ChannelGroup, ChannelGroup.id == ChannelGroupChannel.group_id)
            .where(
                MonitorChannelGroup.monitor_id == monitor.id,
                MonitorChannelGroup.workspace_id == workspace_id,
                ChannelGroupChannel.workspace_id == workspace_id,
                ChannelGroup.workspace_id == workspace_id,
            )
        )
        statement = select(Channel).where(
            Channel.workspace_id == workspace_id,
            Channel.enabled.is_(True),
            or_(
                Channel.id.in_(stored_ids),
                Channel.id.in_(member_ids),
            ),
        )
    statement = statement.order_by(Channel.created_at, Channel.id)
    return list(await session.scalars(statement))


async def list_monitor_channel_ids(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
) -> list[uuid.UUID]:
    """Stored channel ids, ordered by the channel's created_at then id.

    Empty when the set has never been replaced. After a replace, a disabled
    channel that remains selected is included. Raises when the monitor is
    not in this workspace.
    """
    monitor = await get_monitor(session, workspace_id, monitor_id)
    grouped = await channel_ids_by_monitor(session, [monitor])
    return grouped[monitor.id]


async def channel_ids_by_monitor(
    session: AsyncSession,
    monitors: Sequence[Monitor],
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Stored ids for monitors already loaded in their own workspaces.

    A monitor whose set has never been replaced maps to an empty list.
    """
    result = {monitor.id: [] for monitor in monitors}
    customized = [monitor for monitor in monitors if monitor.channels_customized]
    if not customized:
        return result

    workspace_by_monitor = {monitor.id: monitor.workspace_id for monitor in customized}
    rows = (
        await session.execute(
            select(
                MonitorChannel.monitor_id,
                MonitorChannel.workspace_id,
                Channel.id,
                Channel.workspace_id,
            )
            .join(Channel, Channel.id == MonitorChannel.channel_id)
            .where(
                MonitorChannel.monitor_id.in_(list(workspace_by_monitor)),
                MonitorChannel.workspace_id.in_(set(workspace_by_monitor.values())),
            )
            .order_by(Channel.created_at, Channel.id)
        )
    ).all()
    for monitor_id, membership_workspace_id, channel_id, channel_workspace_id in rows:
        if (
            membership_workspace_id != workspace_by_monitor.get(monitor_id)
            or channel_workspace_id != membership_workspace_id
        ):
            continue
        result[monitor_id].append(channel_id)
    return result


def _included_in_default_set(monitor: Monitor):
    """True for every channel except another project's telegram chat.

    ``project_id`` is read from config. A missing or blank value is not a
    project, so a legacy telegram row stays in the default set. Other
    channel types are unchanged.
    """
    project_text = func.nullif(
        func.btrim(func.jsonb_extract_path_text(Channel.config, "project_id")),
        "",
    )
    scoped = and_(
        Channel.type == ChannelType.TELEGRAM.value,
        project_text.is_not(None),
    )
    if monitor.project_id is None:
        return ~scoped
    return or_(~scoped, project_text == str(monitor.project_id))


def _require_channel_ids(channel_ids: object) -> list[uuid.UUID]:
    if not isinstance(channel_ids, list):
        raise InvalidMonitor("Channel ids must be a list.")
    cleaned: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for value in channel_ids:
        if not isinstance(value, uuid.UUID):
            raise InvalidMonitor("Channel id must be a UUID.")
        if value in seen:
            raise InvalidMonitor("Channel ids must be unique.")
        seen.add(value)
        cleaned.append(value)
    return cleaned


async def _require_workspace_channels(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    channel_ids: list[uuid.UUID],
) -> None:
    if not channel_ids:
        return
    found = set(
        await session.scalars(
            select(Channel.id).where(
                Channel.workspace_id == workspace_id,
                Channel.id.in_(channel_ids),
            )
        )
    )
    if found != set(channel_ids):
        raise InvalidMonitor("Channel is not in this workspace.")
