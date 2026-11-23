"""Outbound HTTP and SMTP. Callers inject a stand-in in tests."""

import asyncio
import logging
import smtplib
import ssl
from collections.abc import Callable, Iterable
from email.message import EmailMessage
from typing import Any, Protocol

import httpcore
import httpx

from alertify.notifications.channels._url import check_http_url
from alertify.notifications.errors import DeliveryError

_TIMEOUT_SECONDS = 10.0


class HttpResponse:
    """The status code a channel uses to decide success."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class Transport(Protocol):
    """What a channel sender needs. The default talks to the network."""

    async def request(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> HttpResponse: ...

    async def send_mail(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        sender: str,
        recipient: str,
        subject: str,
        body: str,
        starttls: bool,
        html: str | None = None,
    ) -> None: ...


def _silence_http_logs() -> None:
    """httpx logs the full request URL at INFO. That URL can hold a bot token."""
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def raise_for_status(status_code: int) -> None:
    """2xx is success. 429 and 5xx can be retried. Any other status cannot."""
    if 200 <= status_code < 300:
        return
    retryable = status_code == 429 or status_code >= 500
    raise DeliveryError(f"HTTP {status_code}", retryable=retryable)


def error_from_httpx(exc: BaseException) -> DeliveryError | None:
    """Map a timeout or connection failure. The message omits the URL."""
    if isinstance(exc, httpx.TimeoutException):
        return DeliveryError("Request timed out", retryable=True)
    if isinstance(exc, httpx.NetworkError):
        return DeliveryError("Connection failed", retryable=True)
    return None


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Open TCP to addresses a URL check already accepted.

    ``connect_tcp`` receives the URL hostname and does not resolve it. The
    Host header and TLS SNI stay on that hostname because the request URL
    is unchanged.
    """

    def __init__(self, addresses: tuple[str, ...]) -> None:
        self._addresses = addresses
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        del host
        last: BaseException | None = None
        for address in self._addresses:
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, TimeoutError, OSError) as exc:
                last = exc
        if last is not None:
            raise last
        raise httpcore.ConnectError("Connection failed")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        del path, timeout, socket_options
        raise httpcore.ConnectError("Connection failed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class HttpxSmtpTransport:
    """HTTP through httpx and email through smtplib on a worker thread."""

    def __init__(
        self,
        *,
        timeout: float = _TIMEOUT_SECONDS,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self._timeout = timeout
        # A factory is a test stand-in. The real client pins the checked addresses.
        self._client_factory = client_factory

    def _open_pinned_client(self, addresses: tuple[str, ...]) -> httpx.AsyncClient:
        """httpx keeps the URL host for Host and SNI. TCP uses ``addresses``."""
        transport = httpx.AsyncHTTPTransport(retries=0)
        transport._pool._network_backend = _PinnedBackend(addresses)  # type: ignore[attr-defined]
        return httpx.AsyncClient(
            timeout=self._timeout,
            follow_redirects=False,
            transport=transport,
        )

    async def request(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        _silence_http_logs()
        try:
            checked = check_http_url(url, https_only=False)
        except DeliveryError:
            raise DeliveryError("Invalid channel config", retryable=False) from None
        if self._client_factory is None:
            client_cm = self._open_pinned_client(checked.addresses)
        else:
            client_cm = self._client_factory()
        try:
            async with client_cm as client:
                response = await client.request(
                    method,
                    checked.url,
                    json=json,
                    headers=headers,
                )
        except Exception as exc:
            mapped = error_from_httpx(exc)
            if mapped is None:
                raise
            raise mapped from None
        return HttpResponse(status_code=response.status_code)

    async def send_mail(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        sender: str,
        recipient: str,
        subject: str,
        body: str,
        starttls: bool,
        html: str | None = None,
    ) -> None:
        await asyncio.to_thread(
            _smtp_send,
            host=host,
            port=port,
            username=username,
            password=password,
            sender=sender,
            recipient=recipient,
            subject=subject,
            body=body,
            starttls=starttls,
            html=html,
        )


def _smtp_send(
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    sender: str,
    recipient: str,
    subject: str,
    body: str,
    starttls: bool,
    html: str | None = None,
) -> None:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    if html:
        message.add_alternative(html, subtype="html")
    try:
        with smtplib.SMTP(host, port, timeout=_TIMEOUT_SECONDS) as smtp:
            if starttls:
                smtp.starttls(context=ssl.create_default_context())
            if username:
                smtp.login(username, password)
            smtp.send_message(message)
    except (TimeoutError, OSError, smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected):
        raise DeliveryError("Email delivery failed", retryable=True) from None
    except smtplib.SMTPException:
        raise DeliveryError("Email delivery failed", retryable=False) from None


default_transport = HttpxSmtpTransport()
