"""Discord HTTP API. Callers inject a stand-in in tests so they never dial out.

Nothing here logs the bot token, the Authorization header, or the request URL.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import httpx

_API_ROOT = "https://discord.com/api/v10"
_USER_AGENT = "Alerty (https://alerty.in, 1.0)"
_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class DiscordHttpResult:
    """Status and parsed JSON. ``status_code`` 0 means the call did not complete.

    A redirect is returned as its status. This client does not follow it.
    """

    status_code: int
    body: object


class DiscordClient(Protocol):
    """The calls connect, callback, and channel listing need."""

    async def get(self, path: str, *, token: str) -> DiscordHttpResult: ...


def open_client() -> httpx.AsyncClient:
    """The process HTTP client. Redirects are not followed."""
    return httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False)


class HttpxDiscordClient:
    """GET against the Discord API with the bot token."""

    def __init__(self, client_factory: Callable[[], httpx.AsyncClient] | None = None) -> None:
        self._client_factory = client_factory or open_client

    async def get(self, path: str, *, token: str) -> DiscordHttpResult:
        # httpx logs the request URL. The token is in the header, not the URL.
        # Keep those loggers quiet anyway, and do not log the header.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        headers = {
            "Authorization": f"Bot {token}",
            "User-Agent": _USER_AGENT,
        }
        try:
            async with self._client_factory() as client:
                response = await client.get(_API_ROOT + path, headers=headers)
        except Exception:
            return DiscordHttpResult(status_code=0, body=None)
        return DiscordHttpResult(status_code=response.status_code, body=_json_body(response))


def _json_body(response: httpx.Response) -> object:
    try:
        return response.json()
    except Exception:
        return None


default_discord_client = HttpxDiscordClient()
