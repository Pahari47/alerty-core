"""Slack OAuth token exchange. Callers inject a stand-in so tests never dial out.

Nothing here logs the client secret, the OAuth code, the access token, or a
webhook URL. Redirects are not followed.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

import httpx

_TOKEN_URL = "https://slack.com/api/oauth.v2.access"
_USER_AGENT = "Alerty (https://alerty.in, 1.0)"
_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class SlackHttpResult:
    """Status and parsed JSON. ``status_code`` 0 means the call did not complete.

    A redirect is returned as its status. This client does not follow it.
    """

    status_code: int
    body: object


class SlackClient(Protocol):
    """The token exchange the callback needs."""

    async def exchange(self, form: Mapping[str, str]) -> SlackHttpResult: ...


def open_client() -> httpx.AsyncClient:
    """The process HTTP client. Redirects are not followed."""
    return httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False)


class HttpxSlackClient:
    """POST the OAuth code to Slack. The bot access token is not stored here."""

    def __init__(self, client_factory: Callable[[], httpx.AsyncClient] | None = None) -> None:
        self._client_factory = client_factory or open_client

    async def exchange(self, form: Mapping[str, str]) -> SlackHttpResult:
        # httpx logs request URLs. The secret is in the body, not the URL.
        # Keep those loggers quiet anyway, and do not log the body.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        data = {
            "client_id": form["client_id"],
            "client_secret": form["client_secret"],
            "code": form["code"],
            "redirect_uri": form["redirect_uri"],
        }
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": _USER_AGENT,
        }
        try:
            async with self._client_factory() as client:
                response = await client.post(_TOKEN_URL, data=data, headers=headers)
        except Exception:
            return SlackHttpResult(status_code=0, body=None)
        return SlackHttpResult(status_code=response.status_code, body=_json_body(response))


def _json_body(response: httpx.Response) -> object:
    try:
        return response.json()
    except Exception:
        return None


default_slack_client = HttpxSlackClient()
