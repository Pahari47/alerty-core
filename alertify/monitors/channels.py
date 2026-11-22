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
from dataclasses import dataclass

from sqlalchemy import Text, and_, cast, column, func, or_, select, true, union, values
from sqlalchemy.dialects.postgresql import UUID as PgUUID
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


@dataclass(frozen=True)
class AlertChannel:
    """One channel the monitors table shows. Config and secrets stay out."""

    id: uuid.UUID
    name: str
    type: str
    enabled: bool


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


async def alert_channels_by_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitors: Sequence[Monitor],
) -> dict[uuid.UUID, list[AlertChannel]]:
    """Channels the monitors table shows, keyed by monitor id.

    This is not the sender's enabled-only set from ``channels_for_alert``.
    A monitor whose set was never replaced and that has no attached group
    gets every enabled channel in the workspace that passes
    ``_included_in_default_set``. Any other monitor gets each distinct
    channel stored on it or currently in an attached group, including a
    disabled channel and a telegram chat from another project. An empty
    group adds nothing. Order is channel ``created_at``, then id. The list
    is loaded together, not once per monitor. Config is not returned.
    """
    result: dict[uuid.UUID, list[AlertChannel]] = {monitor.id: [] for monitor in monitors}
    owned = [monitor for monitor in monitors if monitor.workspace_id == workspace_id]
    if not owned:
        return result

    owned_ids = [monitor.id for monitor in owned]
    attached = set(
        await session.scalars(
            select(MonitorChannelGroup.monitor_id).where(
                MonitorChannelGroup.workspace_id == workspace_id,
                MonitorChannelGroup.monitor_id.in_(owned_ids),
            )
        )
    )
    default = [
        monitor
        for monitor in owned
        if not monitor.channels_customized and monitor.id not in attached
    ]
    explicit = [
        monitor for monitor in owned if monitor.channels_customized or monitor.id in attached
    ]
    if default:
        rows = await session.execute(_default_alert_statement(workspace_id, default))
        _append_alert_channels(result, rows)
    if explicit:
        rows = await session.execute(
            _explicit_alert_statement(workspace_id, [monitor.id for monitor in explicit])
        )
        _append_alert_channels(result, rows)
    return result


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
    project_text = _telegram_project_text()
    scoped = _scoped_telegram(project_text)
    if monitor.project_id is None:
        return ~scoped
    return or_(~scoped, project_text == str(monitor.project_id))


def _included_for_project_column(project_id_column):
    """Same rule as ``_included_in_default_set`` for a project id column.

    A null project id keeps only channels that are not a scoped telegram
    chat. A set project id also keeps a telegram chat stored for that project.
    """
    project_text = _telegram_project_text()
    scoped = _scoped_telegram(project_text)
    return or_(
        ~scoped,
        and_(
            project_id_column.is_not(None),
            project_text == cast(project_id_column, Text()),
        ),
    )


def _telegram_project_text():
    return func.nullif(
        func.btrim(func.jsonb_extract_path_text(Channel.config, "project_id")),
        "",
    )


def _scoped_telegram(project_text):
    return and_(
        Channel.type == ChannelType.TELEGRAM.value,
        project_text.is_not(None),
    )


def _default_alert_statement(workspace_id: uuid.UUID, monitors: Sequence[Monitor]):
    """Enabled default-set channels for every monitor, in one cross join."""
    seen: set[uuid.UUID] = set()
    pairs_data: list[tuple[uuid.UUID, uuid.UUID | None]] = []
    for monitor in monitors:
        if monitor.id in seen:
            continue
        seen.add(monitor.id)
        pairs_data.append((monitor.id, monitor.project_id))
    pairs = values(
        column("monitor_id", PgUUID(as_uuid=True)),
        column("project_id", PgUUID(as_uuid=True)),
        name="default_monitor",
    ).data(pairs_data)
    return (
        select(
            pairs.c.monitor_id,
            Channel.id,
            Channel.name,
            Channel.type,
            Channel.enabled,
        )
        .select_from(Channel)
        .join(pairs, true())
        .where(
            Channel.workspace_id == workspace_id,
            Channel.enabled.is_(True),
            _included_for_project_column(pairs.c.project_id),
        )
        .order_by(Channel.created_at, Channel.id)
    )


def _explicit_alert_statement(workspace_id: uuid.UUID, monitor_ids: list[uuid.UUID]):
    """Stored channels and current group members, including disabled ones."""
    stored = select(
        MonitorChannel.monitor_id.label("monitor_id"),
        MonitorChannel.channel_id.label("channel_id"),
    ).where(
        MonitorChannel.workspace_id == workspace_id,
        MonitorChannel.monitor_id.in_(monitor_ids),
    )
    members = (
        select(
            MonitorChannelGroup.monitor_id.label("monitor_id"),
            ChannelGroupChannel.channel_id.label("channel_id"),
        )
        .join(
            ChannelGroup,
            and_(
                ChannelGroup.id == MonitorChannelGroup.group_id,
                ChannelGroup.workspace_id == workspace_id,
            ),
        )
        .join(
            ChannelGroupChannel,
            and_(
                ChannelGroupChannel.group_id == MonitorChannelGroup.group_id,
                ChannelGroupChannel.workspace_id == workspace_id,
            ),
        )
        .where(
            MonitorChannelGroup.workspace_id == workspace_id,
            MonitorChannelGroup.monitor_id.in_(monitor_ids),
        )
    )
    chosen = union(stored, members).subquery("chosen_channels")
    return (
        select(
            chosen.c.monitor_id,
            Channel.id,
            Channel.name,
            Channel.type,
            Channel.enabled,
        )
        .join(Channel, Channel.id == chosen.c.channel_id)
        .where(Channel.workspace_id == workspace_id)
        .order_by(Channel.created_at, Channel.id)
    )


def _append_alert_channels(result: dict[uuid.UUID, list[AlertChannel]], rows) -> None:
    for monitor_id, channel_id, name, channel_type, enabled in rows:
        bucket = result.get(monitor_id)
        if bucket is None:
            continue
        bucket.append(
            AlertChannel(
                id=channel_id,
                name=name,
                type=channel_type,
                enabled=enabled,
            )
        )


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
