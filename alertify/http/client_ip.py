"""Client address for rate limits.

``X-Real-IP`` is used only when it is one address. ``X-Forwarded-For`` is
ignored because the caller can put any address on the left.
"""

import ipaddress

from starlette.requests import Request


def client_ip(request: Request) -> str:
    """The proxy-provided address, the socket host, or ``unknown``."""
    real = request.headers.get("x-real-ip")
    if real is not None and _single_address(real.strip()):
        return real.strip()
    client = request.client
    if client is not None and client.host:
        return client.host
    return "unknown"


def _single_address(value: str) -> bool:
    if not value or "," in value or any(character.isspace() for character in value):
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True
