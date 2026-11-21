"""Signed OAuth state for the Discord connect redirect.

The value is HMAC-SHA256 over a JSON payload, not a session JWT. A session
cookie is a three-part HS256 token with ``sub``. This value has two parts and
a ``discord-oauth`` purpose, so it cannot be read as a session.
"""

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

_PURPOSE = "discord-oauth"
_TTL_SECONDS = 10 * 60
_MAX_TOKEN_LENGTH = 2000
_URLSAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
# Nonce -> expiry timestamp. A restart forgets the set, so a token can be
# read again until its original expiry. The token itself is not stored.
_used_nonces: dict[str, int] = {}


@dataclass(frozen=True)
class DiscordOAuthState:
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    expires_at: datetime


def sign_discord_state(
    *,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    secret: str,
    now: datetime | None = None,
    ttl_seconds: int = _TTL_SECONDS,
) -> str:
    """Url-safe state bound to this user and workspace. It expires in 10 minutes."""
    issued = now or datetime.now(timezone.utc)
    payload = {
        "exp": int((issued + timedelta(seconds=ttl_seconds)).timestamp()),
        "nonce": secrets.token_urlsafe(16),
        "purpose": _PURPOSE,
        "user_id": str(user_id),
        "workspace_id": str(workspace_id),
    }
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    signature = hmac.new(_secret_bytes(secret), body, hashlib.sha256).digest()
    return _encode(body) + "." + _encode(signature)


def read_discord_state(
    token: object,
    *,
    secret: str,
    now: datetime | None = None,
) -> DiscordOAuthState | None:
    """Return the payload when the signature, purpose, and expiry all hold."""
    if not isinstance(token, str) or len(token) > _MAX_TOKEN_LENGTH:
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
    return _payload(body, now or datetime.now(timezone.utc))


def _payload(body: bytes, now: datetime) -> DiscordOAuthState | None:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("purpose") != _PURPOSE:
        return None
    exp = payload.get("exp")
    nonce = payload.get("nonce")
    if isinstance(exp, bool) or not isinstance(exp, int):
        return None
    if not isinstance(nonce, str) or not nonce:
        return None
    if int(now.timestamp()) >= exp:
        return None
    if not _accept_nonce(nonce, exp, now):
        return None
    try:
        workspace_id = uuid.UUID(str(payload.get("workspace_id")))
        user_id = uuid.UUID(str(payload.get("user_id")))
    except (ValueError, TypeError, AttributeError):
        return None
    return DiscordOAuthState(
        workspace_id=workspace_id,
        user_id=user_id,
        expires_at=datetime.fromtimestamp(exp, tz=timezone.utc),
    )


def _accept_nonce(nonce: str, exp: int, now: datetime) -> bool:
    """True the first time this nonce is accepted. Later reads are invalid."""
    current = int(now.timestamp())
    stale = [item for item, expires in _used_nonces.items() if current >= expires]
    for item in stale:
        del _used_nonces[item]
    if nonce in _used_nonces:
        return False
    _used_nonces[nonce] = exp
    return True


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
