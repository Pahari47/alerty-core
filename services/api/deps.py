"""Request dependencies. Business rules stay in alertify."""

from collections.abc import AsyncIterator, Callable

from fastapi import Cookie, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.errors import InvalidToken
from alertify.auth.google import GoogleClaims, verify_google_id_token
from alertify.auth.service import AuthContext, load_user_context
from alertify.auth.tokens import read_user_id
from alertify.config import settings
from alertify.db.session import session_factory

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
    if not session_token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        user_id = read_user_id(session_token, secret=settings.auth_secret)
    except InvalidToken as exc:
        raise HTTPException(status_code=401, detail="Not authenticated") from exc
    context = await load_user_context(session, user_id)
    if context is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return context
