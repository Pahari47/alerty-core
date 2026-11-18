"""Groups attached to a monitor.

Attaching a non-empty list marks the monitor customized and does not copy
group members into ``monitor_channels``. An empty list detaches every group
and leaves the explicit channel ids and ``channels_customized`` as they were.
This module flushes and does not commit.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.monitoring import ChannelGroup, Monitor, MonitorChannelGroup
from alertify.monitors.errors import InvalidMonitor
from alertify.monitors.service import get_monitor


async def replace_monitor_groups(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    group_ids: list[uuid.UUID],
) -> Monitor:
    """Replace the groups attached to this monitor.

    A duplicate id, or an id that is not a group in this workspace, raises
    before any attachment changes. An empty list detaches every group and
    leaves ``channel_ids`` and ``channels_customized`` unchanged. A non-empty
    list sets ``channels_customized`` and does not insert ``monitor_channels``
    rows. Status and events are left alone.
    """
    monitor = await get_monitor(session, workspace_id, monitor_id)
    cleaned = _require_group_ids(group_ids)
    await _require_workspace_groups(session, workspace_id, cleaned)

    existing = (
        await session.scalars(
            select(MonitorChannelGroup).where(
                MonitorChannelGroup.monitor_id == monitor.id,
                MonitorChannelGroup.workspace_id == workspace_id,
            )
        )
    ).all()
    for row in existing:
        await session.delete(row)
    await session.flush()

    for group_id in cleaned:
        session.add(
            MonitorChannelGroup(
                workspace_id=workspace_id,
                monitor_id=monitor.id,
                group_id=group_id,
            )
        )
    if cleaned:
        monitor.channels_customized = True
    await session.flush()
    await session.refresh(monitor)
    return monitor


async def list_monitor_group_ids(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
) -> list[uuid.UUID]:
    """Attached group ids, ordered by group name then id.

    Empty when none are attached. Raises when the monitor is not in this
    workspace.
    """
    monitor = await get_monitor(session, workspace_id, monitor_id)
    grouped = await group_ids_by_monitor(session, [monitor])
    return grouped[monitor.id]


async def group_ids_by_monitor(
    session: AsyncSession,
    monitors: Sequence[Monitor],
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Attached group ids for monitors already loaded in their own workspaces.

    A monitor with no groups maps to an empty list. Order is group name, then id.
    """
    result = {monitor.id: [] for monitor in monitors}
    if not monitors:
        return result
    workspace_by_monitor = {monitor.id: monitor.workspace_id for monitor in monitors}
    rows = (
        await session.execute(
            select(
                MonitorChannelGroup.monitor_id,
                MonitorChannelGroup.workspace_id,
                ChannelGroup.id,
                ChannelGroup.workspace_id,
            )
            .join(ChannelGroup, ChannelGroup.id == MonitorChannelGroup.group_id)
            .where(
                MonitorChannelGroup.monitor_id.in_(list(workspace_by_monitor)),
                MonitorChannelGroup.workspace_id.in_(set(workspace_by_monitor.values())),
            )
            .order_by(ChannelGroup.name, ChannelGroup.id)
        )
    ).all()
    for monitor_id, membership_workspace_id, group_id, group_workspace_id in rows:
        if (
            membership_workspace_id != workspace_by_monitor.get(monitor_id)
            or group_workspace_id != membership_workspace_id
        ):
            continue
        result[monitor_id].append(group_id)
    return result


def _require_group_ids(group_ids: object) -> list[uuid.UUID]:
    if not isinstance(group_ids, list):
        raise InvalidMonitor("Group ids must be a list.")
    cleaned: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for value in group_ids:
        if not isinstance(value, uuid.UUID):
            raise InvalidMonitor("Group id must be a UUID.")
        if value in seen:
            raise InvalidMonitor("Group ids must be unique.")
        seen.add(value)
        cleaned.append(value)
    return cleaned


async def _require_workspace_groups(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    group_ids: list[uuid.UUID],
) -> None:
    if not group_ids:
        return
    found = set(
        await session.scalars(
            select(ChannelGroup.id).where(
                ChannelGroup.workspace_id == workspace_id,
                ChannelGroup.id.in_(group_ids),
            )
        )
    )
    if found != set(group_ids):
        raise InvalidMonitor("Group is not in this workspace.")
