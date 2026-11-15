"""Shared URL checks. Error text does not echo the value."""

from urllib.parse import urlsplit

from alertify.notifications.errors import DeliveryError


def require_http_url(value: object, *, https_only: bool) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DeliveryError("Invalid channel config", retryable=False)
    parsed = urlsplit(value.strip())
    allowed = ("https",) if https_only else ("http", "https")
    if parsed.scheme not in allowed or not parsed.netloc:
        raise DeliveryError("Invalid channel config", retryable=False)
    return value.strip()
