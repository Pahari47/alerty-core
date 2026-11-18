"""Create and edit channel groups.

A group is a named bundle of channels. It is not a send target. This module
flushes and does not commit, and it does not log channel config.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.channel_groups.errors import ChannelGroupNotFound, InvalidChannelGroup
from alertify.db.models.delivery import Channel
from alertify.db.models.monitoring import ChannelGroup, ChannelGroupChannel

_NAME_MAX = 200
_NAME_UNIQUE = "uq_channel_groups_workspace_id_name"


class _UnsetType:
    pass


_UNSET = _UnsetType()


async def create_channel_group(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    name: str,
    channel_ids: list[uuid.UUID],
) -> ChannelGroup:
    """Insert a group and its members.

    ``name`` is stripped. ``channel_ids`` must contain at least one id.
    A duplicate id, an id outside this workspace, or a name already used
    here raises before any row is inserted.
    """
    cleaned_name = _require_name(name)
    cleaned_ids = _require_member_ids(channel_ids, allow_empty=False)
    await _require_workspace_channels(session, workspace_id, cleaned_ids)
    await _require_unique_name(session, workspace_id, cleaned_name)
    group = ChannelGroup(workspace_id=workspace_id, name=cleaned_name)
    try:
        async with session.begin_nested():
            session.add(group)
            await session.flush()
            for channel_id in cleaned_ids:
                session.add(
                    ChannelGroupChannel(
                        workspace_id=workspace_id,
                        group_id=group.id,
                        channel_id=channel_id,
                    )
                )
            await session.flush()
    except IntegrityError as exc:
        _raise_name_conflict(exc)
    await session.refresh(group)
    return group


async def list_channel_groups(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> list[ChannelGroup]:
    """List this workspace's groups by name, then id."""
    statement = (
        select(ChannelGroup)
        .where(ChannelGroup.workspace_id == workspace_id)
        .order_by(ChannelGroup.name.asc(), ChannelGroup.id.asc())
    )
    return list(await session.scalars(statement))


async def update_channel_group(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    name: object = _UNSET,
    channel_ids: object = _UNSET,
) -> ChannelGroup:
    """Change the name, the members, or both.

    An omitted field stays. A present ``channel_ids`` replaces the members,
    including an empty list. A duplicate id, an unknown channel, or a name
    already used in this workspace raises and changes nothing.
    """
    group = await get_channel_group(session, workspace_id, group_id)
    new_name = _UNSET if name is _UNSET else _require_name(name)
    new_ids = _UNSET if channel_ids is _UNSET else _require_member_ids(channel_ids, allow_empty=True)
    if isinstance(new_ids, list):
        await _require_workspace_channels(session, workspace_id, new_ids)
    if isinstance(new_name, str) and new_name != group.name:
        await _require_unique_name(session, workspace_id, new_name, ignore_id=group.id)
    try:
        async with session.begin_nested():
            if isinstance(new_name, str):
                group.name = new_name
            if isinstance(new_ids, list):
                await _replace_members(session, workspace_id, group.id, new_ids)
                group.updated_at = func.now()
            await session.flush()
    except IntegrityError as exc:
        _raise_name_conflict(exc)
    await session.refresh(group)
    return group


async def delete_channel_group(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    group_id: uuid.UUID,
) -> None:
    """Delete the group and its monitor attachments.

    Channels stay. A monitor's explicit channel ids and ``channels_customized``
    are left as they are. A missing group, including one in another workspace,
    raises ChannelGroupNotFound.
    """
    group = await get_channel_group(session, workspace_id, group_id)
    await session.delete(group)
    await session.flush()


async def get_channel_group(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    group_id: uuid.UUID,
) -> ChannelGroup:
    """Return the group in this workspace, or the same error as a missing id."""
    group = await session.scalar(
        select(ChannelGroup).where(
            ChannelGroup.id == group_id,
            ChannelGroup.workspace_id == workspace_id,
        )
    )
    if group is None:
        raise ChannelGroupNotFound
    return group


async def channel_ids_by_group(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    group_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Member channel ids for these groups, ordered by channel created_at then id.

    A group with no members maps to an empty list. Ids outside this workspace
    are omitted.
    """
    result = {group_id: [] for group_id in group_ids}
    if not result:
        return result
    rows = (
        await session.execute(
            select(ChannelGroupChannel.group_id, Channel.id)
            .join(Channel, Channel.id == ChannelGroupChannel.channel_id)
            .where(
                ChannelGroupChannel.workspace_id == workspace_id,
                ChannelGroupChannel.group_id.in_(list(result)),
                Channel.workspace_id == workspace_id,
            )
            .order_by(Channel.created_at, Channel.id)
        )
    ).all()
    for group_id, channel_id in rows:
        bucket = result.get(group_id)
        if bucket is not None:
            bucket.append(channel_id)
    return result


async def _replace_members(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    group_id: uuid.UUID,
    channel_ids: list[uuid.UUID],
) -> None:
    existing = (
        await session.scalars(
            select(ChannelGroupChannel).where(
                ChannelGroupChannel.group_id == group_id,
                ChannelGroupChannel.workspace_id == workspace_id,
            )
        )
    ).all()
    for row in existing:
        await session.delete(row)
    await session.flush()
    for channel_id in channel_ids:
        session.add(
            ChannelGroupChannel(
                workspace_id=workspace_id,
                group_id=group_id,
                channel_id=channel_id,
            )
        )


async def _require_unique_name(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    name: str,
    *,
    ignore_id: uuid.UUID | None = None,
) -> None:
    statement = select(ChannelGroup.id).where(
        ChannelGroup.workspace_id == workspace_id,
        ChannelGroup.name == name,
    )
    if ignore_id is not None:
        statement = statement.where(ChannelGroup.id != ignore_id)
    found = await session.scalar(statement)
    if found is not None:
        raise InvalidChannelGroup("Group name is already used.")


def _require_name(name: object) -> str:
    if not isinstance(name, str):
        raise InvalidChannelGroup("Name must be a string.")
    trimmed = name.strip()
    if not trimmed or len(trimmed) > _NAME_MAX:
        raise InvalidChannelGroup("Name must be between 1 and 200 characters.")
    return trimmed


def _require_member_ids(channel_ids: object, *, allow_empty: bool) -> list[uuid.UUID]:
    if not isinstance(channel_ids, list):
        raise InvalidChannelGroup("Channel ids must be a list.")
    cleaned: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for value in channel_ids:
        if not isinstance(value, uuid.UUID):
            raise InvalidChannelGroup("Channel id must be a UUID.")
        if value in seen:
            raise InvalidChannelGroup("Channel ids must be unique.")
        seen.add(value)
        cleaned.append(value)
    if not allow_empty and not cleaned:
        raise InvalidChannelGroup("A group must include at least one channel.")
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
        raise InvalidChannelGroup("Channel is not in this workspace.")


def _raise_name_conflict(exc: IntegrityError) -> None:
    if _constraint_name(exc) == _NAME_UNIQUE:
        raise InvalidChannelGroup("Group name is already used.") from exc
    raise exc


def _constraint_name(exc: IntegrityError) -> str | None:
    orig = getattr(exc, "orig", None)
    seen: set[int] = set()
    while orig is not None and id(orig) not in seen:
        seen.add(id(orig))
        name = getattr(orig, "constraint_name", None)
        if name:
            return str(name)
        orig = getattr(orig, "orig", None) or getattr(orig, "__cause__", None)
    text = str(exc.orig) if exc.orig is not None else str(exc)
    if _NAME_UNIQUE in text:
        return _NAME_UNIQUE
    return None
