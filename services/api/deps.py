"""Request dependencies. Business rules stay in alertify."""

from collections.abc import AsyncIterator, Callable
from datetime import datetime, timezone

from fastapi import Cookie, Depends, Header, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.api_keys import authenticate_api_key
from alertify.billing import DodoClient, default_dodo_client
from alertify.auth.errors import InvalidToken
from alertify.auth.google import GoogleClaims, verify_google_id_token
from alertify.auth.service import AuthContext, load_user_context
from alertify.auth.tokens import read_session
from alertify.config import settings
from alertify.db.models.enums import ApiKeyAccess
from alertify.db.session import session_factory
from alertify.discord.client import DiscordClient, default_discord_client
from alertify.slack.client import SlackClient, default_slack_client
from alertify.telegram.client import TelegramClient, default_telegram_client

_READ_ONLY_DETAIL = "This API key is read-only."
_BILLING_SESSION_DETAIL = "Billing requires a signed-in session."

GoogleVerifier = Callable[[str, str], GoogleClaims]


async def get_session() -> AsyncIterator[AsyncSession]:
    async with session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


def get_google_verifier() -> GoogleVerifier:
    return verify_google_id_token


async def get_current_context(
    session: AsyncSession = Depends(get_session),
    session_token: str | None = Cookie(default=None, alias=settings.auth_cookie_name),
) -> AuthContext:
    """Cookie session for /v1/auth. A bearer token is not accepted here."""
    return await _context_from_cookie(session, session_token)


async def get_workspace_context(
    session: AsyncSession = Depends(get_session),
    session_token: str | None = Cookie(default=None, alias=settings.auth_cookie_name),
    authorization: str | None = Header(default=None),
) -> AuthContext:
    """Workspace caller for project, monitor, channel, and API key routes.

    A present Authorization header must be a bearer key. The session cookie is
    ignored in that case. With no Authorization header, the cookie is used.
    A successful bearer check commits last_used_at before the route runs.
    A session cookie is a write caller. A key carries its own access.
    """
    if authorization is not None:
        context = await authenticate_api_key(
            session,
            _bearer_token(authorization),
            datetime.now(timezone.utc),
        )
        if context is None:
            raise HTTPException(status_code=401, detail="Not authenticated")
        await session.commit()
        return context
    return await _context_from_cookie(session, session_token)


def get_discord_client() -> DiscordClient:
    """The process Discord client. Tests override this so they do not call Discord."""
    return default_discord_client


def get_slack_client() -> SlackClient:
    """The process Slack client. Tests override this so they do not call Slack."""
    return default_slack_client


def get_dodo_client() -> DodoClient:
    """The process Dodo client. Tests override this so they do not call Dodo."""
    return default_dodo_client


async def get_billing_session(
    session: AsyncSession = Depends(get_session),
    session_token: str | None = Cookie(default=None, alias=settings.auth_cookie_name),
    authorization: str | None = Header(default=None),
) -> AuthContext:
    """Cookie session for billing. A bearer API key is 403 and is not looked up."""
    if authorization is not None:
        raise HTTPException(status_code=403, detail=_BILLING_SESSION_DETAIL)
    return await _context_from_cookie(session, session_token)


def get_telegram_client() -> TelegramClient:
    """The process Telegram client. Tests override this so they do not call Telegram."""
    return default_telegram_client


def require_write(context: AuthContext = Depends(get_workspace_context)) -> AuthContext:
    """Session and write keys pass. A read-only key is 403 and changes nothing."""
    if context.access != ApiKeyAccess.WRITE.value:
        raise HTTPException(status_code=403, detail=_READ_ONLY_DETAIL)
    return context


async def optional_cookie_context(
    session: AsyncSession,
    session_token: str | None,
) -> AuthContext | None:
    """The cookie's user, or None when it is missing, bad, or revoked.

    ``ver`` must match ``users.session_version``. A token with no ``ver``
    is version 0.
    """
    if not session_token:
        return None
    try:
        user_id, version = read_session(session_token, secret=settings.auth_secret)
    except InvalidToken:
        return None
    context = await load_user_context(session, user_id)
    if context is None or context.user.session_version != version:
        return None
    return context


async def _context_from_cookie(
    session: AsyncSession,
    session_token: str | None,
) -> AuthContext:
    context = await optional_cookie_context(session, session_token)
    if context is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return context


def _bearer_token(authorization: str) -> str:
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(status_code=401, detail="Not authenticated")
    return parts[1]
