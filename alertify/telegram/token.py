"""Signed connect link for a Telegram chat.

The value is HMAC-SHA256 over a JSON payload, not a session JWT. A session
cookie is a three-part HS256 token with ``sub``. This value has two parts
and a ``telegram-connect`` purpose, so it cannot be read as a session.
The token is not logged.
"""

import base64
import binascii
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

_PURPOSE = "telegram-connect"
_TTL_SECONDS = 24 * 60 * 60
_MAX_TOKEN_LENGTH = 4000
_URLSAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
# Nonce -> expiry timestamp. A restart forgets the set, so a token can be
# read again until its original expiry. The token itself is not stored.
_used_nonces: dict[str, int] = {}


@dataclass(frozen=True)
class TelegramConnectToken:
    chat_id: str
    chat_type: str
    chat_title: str
    message_thread_id: str | None
    expires_at: datetime


def sign_connect_token(
    *,
    chat_id: str,
    chat_type: str,
    chat_title: str,
    message_thread_id: str | None,
    secret: str,
    now: datetime | None = None,
    ttl_seconds: int = _TTL_SECONDS,
) -> str:
    """Url-safe token for this chat. It expires in 24 hours."""
    issued = now or datetime.now(timezone.utc)
    payload: dict[str, object] = {
        "chat_id": chat_id,
        "chat_title": chat_title,
        "chat_type": chat_type,
        "exp": int((issued + timedelta(seconds=ttl_seconds)).timestamp()),
        "nonce": secrets.token_urlsafe(16),
        "purpose": _PURPOSE,
    }
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    signature = hmac.new(_secret_bytes(secret), body, hashlib.sha256).digest()
    return _encode(body) + "." + _encode(signature)


def read_connect_token(
    token: object,
    *,
    secret: str,
    now: datetime | None = None,
    consume: bool = True,
) -> TelegramConnectToken | None:
    """Return the payload when the signature, purpose, and expiry all hold.

    ``consume`` marks the nonce used. A later consuming or peeking read of
    that nonce is invalid until the process restarts. A peek does not mark
    the nonce, so a preview can run before connect.
    """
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
    return _payload(body, now or datetime.now(timezone.utc), consume=consume)


def _payload(body: bytes, now: datetime, *, consume: bool) -> TelegramConnectToken | None:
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
    if consume:
        if not _accept_nonce(nonce, exp, now):
            return None
    elif _nonce_used(nonce, now):
        return None
    chat_id = payload.get("chat_id")
    chat_type = payload.get("chat_type")
    chat_title = payload.get("chat_title")
    if not isinstance(chat_id, str) or not isinstance(chat_type, str) or not isinstance(chat_title, str):
        return None
    thread_id: str | None = None
    if "message_thread_id" in payload:
        raw_thread = payload.get("message_thread_id")
        if not isinstance(raw_thread, str) or not raw_thread:
            return None
        thread_id = raw_thread
    return TelegramConnectToken(
        chat_id=chat_id,
        chat_type=chat_type,
        chat_title=chat_title,
        message_thread_id=thread_id,
        expires_at=datetime.fromtimestamp(exp, tz=timezone.utc),
    )


def _accept_nonce(nonce: str, exp: int, now: datetime) -> bool:
    """True the first time this nonce is accepted. Later reads are invalid."""
    _drop_expired(now)
    if nonce in _used_nonces:
        return False
    _used_nonces[nonce] = exp
    return True


def _nonce_used(nonce: str, now: datetime) -> bool:
    _drop_expired(now)
    return nonce in _used_nonces


def _drop_expired(now: datetime) -> None:
    current = int(now.timestamp())
    stale = [item for item, expires in _used_nonces.items() if current >= expires]
    for item in stale:
        del _used_nonces[item]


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
