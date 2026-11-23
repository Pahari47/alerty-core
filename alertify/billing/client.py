"""HTTP calls to Dodo. Tests pass a stand-in so nothing dials out.

The API key is an Authorization header. It is not written to logs, and this
client does not follow redirects. Only the test and live hosts are called.
"""

import logging
from collections.abc import Callable, Mapping
from typing import Protocol

import httpx

from alertify.billing.catalog import dodo_base_url
from alertify.billing.errors import (
    BillingNotConfigured,
    BillingProviderError,
    SubscriptionNotFound,
)
from alertify.config import settings

_USER_AGENT = "Alerty (https://alerty.in, 1.0)"
_TIMEOUT_SECONDS = 10.0
_ID = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")


class DodoClient(Protocol):
    """Checkout, plan change, the portal, and a subscription read."""

    async def create_checkout(self, body: Mapping[str, object]) -> str: ...

    async def change_plan(self, subscription_id: str, body: Mapping[str, object]) -> None: ...

    async def create_portal_session(self, customer_id: str, return_url: str) -> str: ...

    async def retrieve_subscription(self, subscription_id: str) -> dict[str, object]: ...


def open_client() -> httpx.AsyncClient:
    """The process HTTP client. Redirects are not followed."""
    return httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False)


class HttpxDodoClient:
    """Call the test or live host. A non-2xx response raises without its body."""

    def __init__(self, client_factory: Callable[[], httpx.AsyncClient] | None = None) -> None:
        self._client_factory = client_factory or open_client

    async def create_checkout(self, body: Mapping[str, object]) -> str:
        payload = await self._post("/checkouts", body)
        url = payload.get("checkout_url")
        if not isinstance(url, str) or not url:
            raise BillingProviderError
        return url

    async def change_plan(self, subscription_id: str, body: Mapping[str, object]) -> None:
        await self._post(f"/subscriptions/{_path_id(subscription_id)}/change-plan", body)

    async def create_portal_session(self, customer_id: str, return_url: str) -> str:
        # Docs: POST /customers/{customer_id}/customer-portal/session returns link.
        payload = await self._post(
            f"/customers/{_path_id(customer_id)}/customer-portal/session",
            None,
            params={"return_url": return_url},
        )
        link = payload.get("link")
        if not isinstance(link, str) or not link:
            raise BillingProviderError
        return link

    async def retrieve_subscription(self, subscription_id: str) -> dict[str, object]:
        # Docs: GET /subscriptions/{subscription_id}. A 404 is an unknown id.
        return await self._exchange(
            "GET",
            f"/subscriptions/{_path_id(subscription_id)}",
            None,
            not_found=SubscriptionNotFound,
        )

    async def _post(
        self,
        path: str,
        body: Mapping[str, object] | None,
        params: Mapping[str, str] | None = None,
    ) -> dict[str, object]:
        return await self._exchange("POST", path, body, params)

    async def _exchange(
        self,
        method: str,
        path: str,
        body: Mapping[str, object] | None,
        params: Mapping[str, str] | None = None,
        not_found: type[SubscriptionNotFound] | None = None,
    ) -> dict[str, object]:
        token = settings.dodo_payments_api_key.strip()
        base = dodo_base_url()
        if not token or base is None:
            raise BillingNotConfigured
        # httpx logs the URL. The key stays in the header, which is not logged.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": _USER_AGENT,
        }
        try:
            async with self._client_factory() as client:
                response = await client.request(
                    method,
                    f"{base}{path}",
                    headers=headers,
                    params=params,
                    json=dict(body) if body is not None else None,
                )
        except Exception:
            raise BillingProviderError from None
        if not_found is not None and response.status_code == 404:
            raise not_found()
        if response.status_code < 200 or response.status_code >= 300:
            raise BillingProviderError
        if not response.content:
            return {}
        try:
            parsed = response.json()
        except Exception:
            raise BillingProviderError from None
        if not isinstance(parsed, dict):
            raise BillingProviderError
        return parsed


def _path_id(value: str) -> str:
    if not value or any(character not in _ID for character in value):
        raise BillingProviderError
    return value


default_dodo_client = HttpxDodoClient()
