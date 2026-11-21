"""Thin channel group routes. Rules live in alertify.channel_groups."""

from typing import NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import AuthContext
from alertify.channel_groups import (
    ChannelGroupNotFound,
    InvalidChannelGroup,
    channel_ids_by_group,
    create_channel_group,
    delete_channel_group,
    list_channel_groups,
    update_channel_group,
)
from alertify.db.models.monitoring import ChannelGroup
from services.api.channel_group_schemas import (
    ChannelGroupCreateRequest,
    ChannelGroupResponse,
    ChannelGroupUpdateRequest,
    to_channel_group_response,
)
from services.api.deps import get_session
from services.api.limits import limit_read, limit_write

router = APIRouter(prefix="/v1/channel-groups", tags=["channel-groups"])


@router.post("", status_code=201, response_model=ChannelGroupResponse)
async def create_channel_group_route(
    body: ChannelGroupCreateRequest,
    context: AuthContext = Depends(limit_write),
    session: AsyncSession = Depends(get_session),
) -> ChannelGroupResponse:
    try:
        group = await create_channel_group(
            session,
            context.workspace.id,
            name=body.name,
            channel_ids=body.channel_ids,
        )
        response = await _group_response(session, context.workspace.id, group)
    except InvalidChannelGroup as exc:
        _raise_domain(exc)
    await session.commit()
    return response


@router.get("", response_model=list[ChannelGroupResponse])
async def list_channel_groups_route(
    context: AuthContext = Depends(limit_read),
    session: AsyncSession = Depends(get_session),
) -> list[ChannelGroupResponse]:
    groups = await list_channel_groups(session, context.workspace.id)
    grouped = await channel_ids_by_group(
        session,
        context.workspace.id,
        [group.id for group in groups],
    )
    return [
        to_channel_group_response(group, grouped[group.id])
        for group in groups
    ]


@router.patch("/{group_id}", response_model=ChannelGroupResponse)
async def update_channel_group_route(
    group_id: UUID,
    body: ChannelGroupUpdateRequest,
    context: AuthContext = Depends(limit_write),
    session: AsyncSession = Depends(get_session),
) -> ChannelGroupResponse:
    try:
        group = await update_channel_group(
            session,
            context.workspace.id,
            group_id,
            **_updates(body),
        )
        response = await _group_response(session, context.workspace.id, group)
    except (InvalidChannelGroup, ChannelGroupNotFound) as exc:
        _raise_domain(exc)
    await session.commit()
    return response


@router.delete("/{group_id}", status_code=204)
async def delete_channel_group_route(
    group_id: UUID,
    context: AuthContext = Depends(limit_write),
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        await delete_channel_group(session, context.workspace.id, group_id)
    except (InvalidChannelGroup, ChannelGroupNotFound) as exc:
        _raise_domain(exc)
    await session.commit()
    return Response(status_code=204)


async def _group_response(
    session: AsyncSession,
    workspace_id: UUID,
    group: ChannelGroup,
) -> ChannelGroupResponse:
    grouped = await channel_ids_by_group(session, workspace_id, [group.id])
    return to_channel_group_response(group, grouped[group.id])


def _updates(body: ChannelGroupUpdateRequest) -> dict[str, object]:
    """Pass only fields the client sent. Explicit null is rejected earlier."""
    fields = body.model_fields_set
    updates: dict[str, object] = {}
    if "name" in fields:
        updates["name"] = body.name
    if "channel_ids" in fields:
        updates["channel_ids"] = body.channel_ids
    return updates


def _raise_domain(exc: Exception) -> NoReturn:
    if isinstance(exc, InvalidChannelGroup):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, ChannelGroupNotFound):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    raise exc
