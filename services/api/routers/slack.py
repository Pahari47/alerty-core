"""Slack connect routes. Rules live in alertify.slack.

The callback is a browser redirect. It does not return JSON, and it does not
log the OAuth code, the state, the client secret, or the webhook URL.
"""

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.errors import InvalidToken
from alertify.auth.service import AuthContext, load_user_context
from alertify.auth.tokens import read_user_id
from alertify.config import settings
from alertify.slack import SlackNotConfigured, accept_callback, connect_url, list_installs
from alertify.slack.client import SlackClient
from alertify.slack.errors import SlackConnectFailed
from alertify.slack.state import read_slack_state
from services.api.deps import get_session, get_slack_client, get_workspace_context, require_write

router = APIRouter(prefix="/v1/slack", tags=["slack"])


@router.get("/connect")
async def slack_connect(
    context: AuthContext = Depends(require_write),
) -> dict[str, str]:
    try:
        url = connect_url(workspace_id=context.workspace.id, user_id=context.user.id)
    except SlackNotConfigured as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"url": url}


@router.get("/callback")
async def slack_callback(
    request: Request,
    state: str | None = None,
    code: str | None = None,
    error: str | None = None,
    session: AsyncSession = Depends(get_session),
    client: SlackClient = Depends(get_slack_client),
) -> RedirectResponse:
    """Browser return from Slack. The code is exchanged and not forwarded."""
    if error == "access_denied":
        return _redirect("denied")
    if error:
        return _redirect("error")
    context = await _browser_context(session, request.cookies.get(settings.auth_cookie_name))
    claims = None if context is None else read_slack_state(state, secret=settings.auth_secret)
    if (
        context is None
        or claims is None
        or claims.workspace_id != context.workspace.id
        or claims.user_id != context.user.id
        or not isinstance(code, str)
        or not code.strip()
    ):
        return _redirect("error")
    try:
        row = await accept_callback(session, context.workspace.id, code, client)
    except SlackConnectFailed:
        return _redirect("error")
    await session.commit()
    return _redirect("connected", str(row.id))


@router.get("/installs")
async def slack_installs(
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> dict[str, list[dict[str, str]]]:
    rows = await list_installs(session, context.workspace.id)
    return {
        "installs": [
            {
                "id": str(row.id),
                "team_id": row.team_id,
                "team_name": row.team_name,
                "channel_id": row.channel_id,
                "channel_name": row.channel_name,
            }
            for row in rows
        ]
    }


def _redirect(kind: str, install_id: str | None = None) -> RedirectResponse:
    """Always the configured frontend. The query string is not a redirect target."""
    origin = settings.frontend_origin.rstrip("/")
    query: dict[str, str] = {"slack": kind}
    if install_id is not None:
        query["install"] = install_id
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
