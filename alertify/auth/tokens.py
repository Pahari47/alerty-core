"""HS256 session tokens. The subject is the user id. No workspace id is included."""

import uuid
from datetime import datetime, timedelta, timezone

import jwt

from alertify.auth.errors import InvalidToken

_ALGORITHM = "HS256"


def issue_token(
    *,
    user_id: uuid.UUID,
    secret: str,
    ttl_seconds: int,
    now: datetime | None = None,
) -> str:
    issued_at = now or datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "iat": issued_at,
        "exp": issued_at + timedelta(seconds=ttl_seconds),
    }
    token = jwt.encode(payload, secret, algorithm=_ALGORITHM)
    if isinstance(token, bytes):
        return token.decode("ascii")
    return token


def read_user_id(token: str, *, secret: str) -> uuid.UUID:
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[_ALGORITHM],
            options={"require": ["sub", "iat", "exp"]},
        )
        return uuid.UUID(str(payload["sub"]))
    except (jwt.PyJWTError, ValueError) as exc:
        raise InvalidToken from exc
