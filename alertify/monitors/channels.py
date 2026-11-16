"""A monitor's channel set.

Until the set is replaced, the monitor has no rows here and alerts every
enabled channel in the workspace. Replacing stores the ids and marks the
monitor customized, including when the list is empty. Disabled channels may
be stored. This module flushes and does not commit.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.delivery import Channel
from alertify.db.models.monitoring import Monitor, MonitorChannel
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

    Read when the notification rows are inserted. A set that was never
    replaced is every enabled channel in the workspace, including one created
    after the monitor. After a replace, only a stored channel that is still
    enabled is returned. Ordered by channel created_at then id.
    """
    monitor = await get_monitor(session, workspace_id, monitor_id)
    if monitor.channels_customized:
        statement = (
            select(Channel)
            .join(MonitorChannel, MonitorChannel.channel_id == Channel.id)
            .where(
                MonitorChannel.monitor_id == monitor.id,
                MonitorChannel.workspace_id == workspace_id,
                Channel.workspace_id == workspace_id,
                Channel.enabled.is_(True),
            )
        )
    else:
        statement = select(Channel).where(
            Channel.workspace_id == workspace_id,
            Channel.enabled.is_(True),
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
