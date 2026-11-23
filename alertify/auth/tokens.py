"""Session JWTs and one-purpose account tokens.

A session cookie is a three-part HS256 JWT with ``sub`` and ``ver``.
Verification and password-reset values are HMAC-SHA256 over a JSON payload,
two parts, with a purpose field. They cannot be read as a session.
The token text is not logged.
"""

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

import jwt

from alertify.auth.errors import InvalidToken

_ALGORITHM = "HS256"
_EMAIL_VERIFY = "email-verify"
_PASSWORD_RESET = "password-reset"
_EMAIL_VERIFY_TTL = 24 * 60 * 60
_PASSWORD_RESET_TTL = 60 * 60
_MAX_TOKEN_LENGTH = 4000
_MAX_NONCE_LENGTH = 128
_URLSAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


class PasswordResetGrant(NamedTuple):
    """A signed reset token that has not been spent yet.

    ``nonce`` is the single-use value. The caller stores it. This module
    does not. The token text is not logged.
    """

    user_id: uuid.UUID
    nonce: str
    expires_at: datetime


def issue_token(
    *,
    user_id: uuid.UUID,
    secret: str,
    ttl_seconds: int,
    session_version: int = 0,
    now: datetime | None = None,
) -> str:
    """HS256 session token. ``ver`` is the user's session version."""
    issued_at = now or datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "ver": int(session_version),
        "iat": issued_at,
        "exp": issued_at + timedelta(seconds=ttl_seconds),
    }
    token = jwt.encode(payload, secret, algorithm=_ALGORITHM)
    if isinstance(token, bytes):
        return token.decode("ascii")
    return token


def read_session(token: str, *, secret: str) -> tuple[uuid.UUID, int]:
    """Return the user id and session version.

    A token with no ``ver`` claim is version 0, so a deploy does not log
    everyone out. A non-integer ``ver`` is rejected.
    """
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[_ALGORITHM],
            options={"require": ["sub", "iat", "exp"]},
        )
        user_id = uuid.UUID(str(payload["sub"]))
    except (jwt.PyJWTError, ValueError) as exc:
        raise InvalidToken from exc
    version = payload.get("ver", 0)
    if isinstance(version, bool) or not isinstance(version, int):
        raise InvalidToken
    return user_id, version


def read_user_id(token: str, *, secret: str) -> uuid.UUID:
    """The session subject. Account tokens and OAuth state are not sessions."""
    user_id, _version = read_session(token, secret=secret)
    return user_id


def issue_email_verify_token(
    *,
    user_id: uuid.UUID,
    secret: str,
    now: datetime | None = None,
    ttl_seconds: int = _EMAIL_VERIFY_TTL,
) -> str:
    """Url-safe email verification token. It expires in 24 hours."""
    return _issue_account_token(
        purpose=_EMAIL_VERIFY,
        user_id=user_id,
        secret=secret,
        ttl_seconds=ttl_seconds,
        now=now,
    )


def read_email_verify_token(
    token: object,
    *,
    secret: str,
    now: datetime | None = None,
) -> uuid.UUID | None:
    """The user id when the signature, purpose, and expiry all hold.

    The link stays reusable until it expires. The nonce is not stored.
    """
    parsed = _read_account_token(token, purpose=_EMAIL_VERIFY, secret=secret, now=now)
    if parsed is None:
        return None
    return parsed[0]


def issue_password_reset_token(
    *,
    user_id: uuid.UUID,
    secret: str,
    now: datetime | None = None,
    ttl_seconds: int = _PASSWORD_RESET_TTL,
) -> str:
    """Url-safe password reset token. It expires in 1 hour.

    Reading it does not spend the nonce. The caller records the nonce when
    the password change commits.
    """
    return _issue_account_token(
        purpose=_PASSWORD_RESET,
        user_id=user_id,
        secret=secret,
        ttl_seconds=ttl_seconds,
        now=now,
    )


def read_password_reset_token(
    token: object,
    *,
    secret: str,
    now: datetime | None = None,
) -> PasswordResetGrant | None:
    """The user, nonce, and expiry when the signature, purpose, and expiry hold.

    A second read of the same token still returns the grant. Spending the
    nonce is the caller's job. An expired token returns None.
    """
    parsed = _read_account_token(token, purpose=_PASSWORD_RESET, secret=secret, now=now)
    if parsed is None:
        return None
    user_id, nonce, exp = parsed
    return PasswordResetGrant(
        user_id=user_id,
        nonce=nonce,
        expires_at=datetime.fromtimestamp(exp, tz=timezone.utc),
    )


def _issue_account_token(
    *,
    purpose: str,
    user_id: uuid.UUID,
    secret: str,
    ttl_seconds: int,
    now: datetime | None,
) -> str:
    issued = now or datetime.now(timezone.utc)
    payload = {
        "exp": int((issued + timedelta(seconds=ttl_seconds)).timestamp()),
        "nonce": secrets.token_urlsafe(16),
        "purpose": purpose,
        "user_id": str(user_id),
    }
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    signature = hmac.new(_secret_bytes(secret), body, hashlib.sha256).digest()
    return _encode(body) + "." + _encode(signature)


def _read_account_token(
    token: object,
    *,
    purpose: str,
    secret: str,
    now: datetime | None,
) -> tuple[uuid.UUID, str, int] | None:
    if not isinstance(token, str) or not token or len(token) > _MAX_TOKEN_LENGTH:
        return None
    parts = token.split(".")
    if len(parts) != 2:
        return None
    body = _decode(parts[0])
    signature = _decode(parts[1])
    if body is None or signature is None or len(body) > _MAX_TOKEN_LENGTH:
        return None
    expected = hmac.new(_secret_bytes(secret), body, hashlib.sha256).digest()
    if len(signature) != len(expected) or not hmac.compare_digest(signature, expected):
        return None
    return _account_claims(body, purpose, now or datetime.now(timezone.utc))


def _account_claims(body: bytes, purpose: str, now: datetime) -> tuple[uuid.UUID, str, int] | None:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("purpose") != purpose:
        return None
    exp = payload.get("exp")
    nonce = payload.get("nonce")
    if isinstance(exp, bool) or not isinstance(exp, int):
        return None
    if (
        not isinstance(nonce, str)
        or not nonce
        or len(nonce) > _MAX_NONCE_LENGTH
        or nonce != nonce.strip()
    ):
        return None
    if int(now.timestamp()) >= exp:
        return None
    try:
        user_id = uuid.UUID(str(payload.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        return None
    return user_id, nonce, exp


def _secret_bytes(secret: str) -> bytes:
    return secret.encode("utf-8")


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode(value: str) -> bytes | None:
    if not value or any(character not in _URLSAFE for character in value):
        return None
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except (ValueError, binascii.Error):
        return None
