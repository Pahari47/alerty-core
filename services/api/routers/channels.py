"""Thin channel routes. Rules live in alertify.channels."""

from typing import NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import AuthContext
from alertify.channels import (
    ChannelNotFound,
    ChannelSender,
    InvalidChannel,
    create_channel,
    delete_channel,
    deliver_test_alert,
    list_channels,
    send_test_alert,
    update_channel,
)
from alertify.discord.client import DiscordClient
from alertify.discord.errors import DiscordUnavailable
from alertify.notifications.errors import DeliveryError
from alertify.plans import PlanLimit
from services.api.channel_schemas import (
    ChannelCreateRequest,
    ChannelResponse,
    ChannelUpdateRequest,
    to_channel_response,
)
from services.api.deps import get_discord_client, get_session
from services.api.limits import limit_read, limit_test, limit_write

router = APIRouter(prefix="/v1/channels", tags=["channels"])

_DOMAIN_ERRORS = (InvalidChannel, ChannelNotFound, PlanLimit)


def get_test_sender() -> ChannelSender:
    """The process sender. Tests override this so they do not call the network."""
    return deliver_test_alert


@router.post("", status_code=201, response_model=ChannelResponse)
async def create_channel_route(
    body: ChannelCreateRequest,
    context: AuthContext = Depends(limit_write),
    session: AsyncSession = Depends(get_session),
    discord_client: DiscordClient = Depends(get_discord_client),
) -> ChannelResponse:
    try:
        channel = await create_channel(
            session,
            context.workspace.id,
            name=body.name,
            type=body.type,
            config=body.config,
            enabled=body.enabled,
            alert_mode=body.alert_mode,
            discord_client=discord_client,
        )
    except DiscordUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return to_channel_response(channel)


@router.get("", response_model=list[ChannelResponse])
async def list_channels_route(
    context: AuthContext = Depends(limit_read),
    session: AsyncSession = Depends(get_session),
) -> list[ChannelResponse]:
    channels = await list_channels(session, context.workspace.id)
    return [to_channel_response(channel) for channel in channels]


@router.post("/{channel_id}/test", status_code=204)
async def test_channel_route(
    channel_id: UUID,
    context: AuthContext = Depends(limit_test),
    session: AsyncSession = Depends(get_session),
    sender: ChannelSender = Depends(get_test_sender),
) -> Response:
    try:
        await send_test_alert(session, context.workspace.id, channel_id, sender)
    except ChannelNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DeliveryError as exc:
        status = 502 if exc.retryable else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    await session.commit()
    return Response(status_code=204)


@router.patch("/{channel_id}", response_model=ChannelResponse)
async def update_channel_route(
    channel_id: UUID,
    body: ChannelUpdateRequest,
    context: AuthContext = Depends(limit_write),
    session: AsyncSession = Depends(get_session),
    discord_client: DiscordClient = Depends(get_discord_client),
) -> ChannelResponse:
    try:
        channel = await update_channel(
            session,
            context.workspace.id,
            channel_id,
            discord_client=discord_client,
            **_updates(body),
        )
    except DiscordUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return to_channel_response(channel)


@router.delete("/{channel_id}", status_code=204)
async def delete_channel_route(
    channel_id: UUID,
    context: AuthContext = Depends(limit_write),
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        await delete_channel(session, context.workspace.id, channel_id)
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return Response(status_code=204)


def _updates(body: ChannelUpdateRequest) -> dict[str, object]:
    """Pass only fields the client sent, including explicit null."""
    fields = body.model_fields_set
    updates: dict[str, object] = {}
    if "name" in fields:
        updates["name"] = body.name
    if "config" in fields:
        updates["config"] = body.config
    if "enabled" in fields:
        updates["enabled"] = body.enabled
    if "type" in fields:
        updates["channel_type"] = body.type
    if "alert_mode" in fields:
        updates["alert_mode"] = body.alert_mode
    return updates


def _raise_domain(exc: Exception) -> NoReturn:
    if isinstance(exc, (InvalidChannel, PlanLimit)):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, ChannelNotFound):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    raise exc
