"""Telegram Bot API. Callers inject a stand-in so tests never dial out.

The bot token is in the request URL. httpx logs that URL at INFO, so those
loggers are silenced before each call. Nothing here logs the token, the
webhook secret, or a connect link.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

_USER_AGENT = "Alerty (https://alerty.in, 1.0)"
_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class TelegramHttpResult:
    """Status and parsed JSON. ``status_code`` 0 means the call did not complete.

    A redirect is returned as its status. This client does not follow it.
    """

    status_code: int
    body: object


class TelegramClient(Protocol):
    """One Bot API method. ``token`` is placed in the URL by the real client."""

    async def post(self, token: str, method: str, payload: dict[str, Any]) -> TelegramHttpResult: ...


def open_client() -> httpx.AsyncClient:
    """The process HTTP client. Redirects are not followed."""
    return httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False)


class HttpxTelegramClient:
    """POST a Bot API method. The token stays in the URL and out of the logs."""

    def __init__(self, client_factory: Callable[[], httpx.AsyncClient] | None = None) -> None:
        self._client_factory = client_factory or open_client

    async def post(self, token: str, method: str, payload: dict[str, Any]) -> TelegramHttpResult:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        headers = {"User-Agent": _USER_AGENT}
        try:
            async with self._client_factory() as client:
                response = await client.post(
                    f"https://api.telegram.org/bot{token}/{method}",
                    json=payload,
                    headers=headers,
                )
        except Exception:
            return TelegramHttpResult(status_code=0, body=None)
        return TelegramHttpResult(status_code=response.status_code, body=_json_body(response))


def _json_body(response: httpx.Response) -> object:
    try:
        return response.json()
    except Exception:
        return None


default_telegram_client = HttpxTelegramClient()
