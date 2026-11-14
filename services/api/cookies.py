"""Session cookie. The token stays in an HttpOnly cookie."""

from starlette.responses import Response

from alertify.config import settings


def cookie_secure() -> bool:
    return settings.environment != "development"


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=settings.auth_cookie_name,
        value=token,
        max_age=settings.auth_token_ttl_seconds,
        path="/",
        secure=cookie_secure(),
        httponly=True,
        samesite="lax",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        key=settings.auth_cookie_name,
        path="/",
        secure=cookie_secure(),
        httponly=True,
        samesite="lax",
    )
