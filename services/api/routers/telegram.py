"""Telegram bot routes. Rules live in alertify.telegram.

The webhook has no session. It does not log the secret header, the bot
token, or the connect link.
"""

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import AuthContext
from alertify.channels.errors import InvalidChannel
from alertify.config import settings
from alertify.plans import PlanLimit
from alertify.telegram import (
    TelegramClient,
    TelegramLinkExpired,
    TelegramNotConfigured,
    TelegramProjectMissing,
    TelegramReplyFailed,
    accept_update,
    bot_username,
    connect_channel,
    pending_chat,
    secret_matches,
)
from services.api.channel_schemas import ChannelResponse, to_channel_response
from services.api.deps import get_session, get_telegram_client
from services.api.limits import limit_read, limit_telegram_connect, limit_telegram_webhook

router = APIRouter(prefix="/v1/telegram", tags=["telegram"])


class TelegramConnectRequest(BaseModel):
    token: str
    project_id: uuid.UUID
    name: str | None = None


@router.post("/webhook", dependencies=[Depends(limit_telegram_webhook)])
async def telegram_webhook(
    request: Request,
    secret_token: str | None = Header(default=None, alias="X-Telegram-Bot-Api-Secret-Token"),
    client: TelegramClient = Depends(get_telegram_client),
) -> Response:
    """Accept one Telegram update. A failed connect reply is 500 so Telegram retries."""
    if not secret_matches(secret_token, settings.telegram_webhook_secret):
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        payload = await request.json()
    except Exception:
        return Response(status_code=200)
    try:
        await accept_update(payload, client)
    except TelegramReplyFailed as exc:
        raise HTTPException(status_code=500, detail="Telegram reply failed") from exc
    return Response(status_code=200)


@router.get("/bot")
async def telegram_bot(
    _: AuthContext = Depends(limit_read),
) -> dict[str, str]:
    try:
        username = bot_username()
    except TelegramNotConfigured as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"username": username}


@router.get("/pending")
async def telegram_pending(
    token: str,
    _: AuthContext = Depends(limit_read),
) -> dict[str, Any]:
    try:
        claims = pending_chat(token, consume=False)
    except TelegramLinkExpired as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "chat_title": claims.chat_title,
        "chat_type": claims.chat_type,
        "message_thread_id": claims.message_thread_id,
    }


@router.post("/connect", status_code=201, response_model=ChannelResponse)
async def telegram_connect(
    body: TelegramConnectRequest,
    context: AuthContext = Depends(limit_telegram_connect),
    session: AsyncSession = Depends(get_session),
) -> ChannelResponse:
    try:
        channel = await connect_channel(
            session,
            context.workspace.id,
            token=body.token,
            project_id=body.project_id,
            name=body.name,
        )
    except (TelegramLinkExpired, TelegramProjectMissing, InvalidChannel, PlanLimit) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await session.commit()
    return to_channel_response(channel)
