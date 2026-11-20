"""Standard Webhooks signature check. The secret and the header are not logged."""

import base64
import hashlib
import hmac
from datetime import datetime

_PREFIX = "whsec_"
_TOLERANCE_SECONDS = 300


def verify_webhook(
    *,
    secret: str,
    webhook_id: str | None,
    webhook_timestamp: str | None,
    body: bytes,
    signature_header: str | None,
    now: datetime,
) -> bool:
    """True when one v1 signature matches and the timestamp is within five minutes.

    Signed content is ``{webhook-id}.{webhook-timestamp}.{raw body}``. A secret
    that starts with ``whsec_`` is base64-decoded after that prefix. Any other
    secret is used as its raw bytes. A bad or missing signature is false.
    """
    secret = secret.strip()
    if not secret or not webhook_id or not webhook_timestamp or not signature_header:
        return False
    try:
        stamp = int(webhook_timestamp)
    except ValueError:
        return False
    now_seconds = int(now.timestamp())
    if abs(now_seconds - stamp) > _TOLERANCE_SECONDS:
        return False
    key = _hmac_key(secret)
    if not key:
        return False
    message = f"{webhook_id}.{webhook_timestamp}.".encode() + body
    digest = hmac.new(key, message, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("ascii")
    for entry in signature_header.split(" "):
        candidate = entry.strip()
        if not candidate.startswith("v1,"):
            continue
        signed = candidate[3:]
        if len(signed) == len(expected) and hmac.compare_digest(signed, expected):
            return True
    return False


def _hmac_key(secret: str) -> bytes | None:
    if secret.startswith(_PREFIX):
        encoded = secret[len(_PREFIX) :]
        try:
            key = base64.b64decode(encoded, validate=True)
        except Exception:
            return None
        return key or None
    return secret.encode()
