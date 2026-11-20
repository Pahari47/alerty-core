"""Discord connect routes. Rules live in alertify.discord.

The callback is a browser redirect. It does not return JSON, and it does not
log the OAuth code, the state, or the bot token.
"""

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.errors import InvalidToken
from alertify.auth.service import AuthContext, load_user_context
from alertify.auth.tokens import read_user_id
from alertify.config import settings
from alertify.discord import (
    DiscordInstallNotFound,
    DiscordNotConfigured,
    DiscordNotInServer,
    DiscordUnavailable,
    connect_url,
    joined_guild_name,
    list_installs,
    list_text_channels,
    upsert_install,
)
from alertify.discord.client import DiscordClient
from alertify.discord.snowflake import is_snowflake
from alertify.discord.state import read_discord_state
from services.api.deps import get_discord_client, get_session, get_workspace_context, require_write

router = APIRouter(prefix="/v1/discord", tags=["discord"])


@router.get("/connect")
async def discord_connect(
    context: AuthContext = Depends(require_write),
    client: DiscordClient = Depends(get_discord_client),
) -> dict[str, str]:
    try:
        url = await connect_url(
            workspace_id=context.workspace.id,
            user_id=context.user.id,
            client=client,
        )
    except DiscordNotConfigured as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"url": url}


@router.get("/callback")
async def discord_callback(
    request: Request,
    state: str | None = None,
    guild_id: str | None = None,
    error: str | None = None,
    session: AsyncSession = Depends(get_session),
    client: DiscordClient = Depends(get_discord_client),
) -> RedirectResponse:
    """Browser return from Discord. The OAuth code is ignored and not forwarded."""
    if error == "access_denied":
        return _redirect("denied")
    if error:
        return _redirect("error")
    context = await _browser_context(session, request.cookies.get(settings.auth_cookie_name))
    claims = None if context is None else read_discord_state(state, secret=settings.auth_secret)
    if (
        context is None
        or claims is None
        or claims.workspace_id != context.workspace.id
        or claims.user_id != context.user.id
        or not isinstance(guild_id, str)
        or not is_snowflake(guild_id)
    ):
        return _redirect("error")
    try:
        guild_name = await joined_guild_name(client, guild_id)
        await upsert_install(session, context.workspace.id, guild_id, guild_name)
    except (DiscordNotConfigured, DiscordNotInServer, DiscordUnavailable):
        return _redirect("error")
    await session.commit()
    return _redirect("connected", guild_id)


@router.get("/guilds")
async def discord_guilds(
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> dict[str, list[dict[str, str]]]:
    rows = await list_installs(session, context.workspace.id)
    return {"guilds": [{"id": row.guild_id, "name": row.guild_name} for row in rows]}


@router.get("/guilds/{guild_id}/channels")
async def discord_guild_channels(
    guild_id: str,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
    client: DiscordClient = Depends(get_discord_client),
) -> dict[str, list[dict[str, str]]]:
    try:
        channels = await list_text_channels(session, context.workspace.id, guild_id, client)
    except DiscordInstallNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (DiscordNotConfigured, DiscordNotInServer) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except DiscordUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"channels": channels}


def _redirect(kind: str, guild_id: str | None = None) -> RedirectResponse:
    """Always the configured frontend. The query string is not a redirect target."""
    origin = settings.frontend_origin.rstrip("/")
    query: dict[str, str] = {"discord": kind}
    if guild_id is not None:
        query["guild"] = guild_id
    return RedirectResponse(url=f"{origin}/channels?{urlencode(query)}", status_code=302)


async def _browser_context(
    session: AsyncSession,
    session_token: str | None,
) -> AuthContext | None:
    """The session cookie, or None. A missing or bad cookie is not a 401."""
    if not session_token:
        return None
    try:
        user_id = read_user_id(session_token, secret=settings.auth_secret)
    except InvalidToken:
        return None
    return await load_user_context(session, user_id)
