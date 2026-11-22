"""Outbound HTTP and SMTP. Callers inject a stand-in in tests."""

import asyncio
import logging
import smtplib
import ssl
from collections.abc import Callable
from email.message import EmailMessage
from typing import Any, Protocol

import httpx

from alertify.notifications.channels._url import require_http_url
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


class HttpxSmtpTransport:
    """HTTP through httpx and email through smtplib on a worker thread."""

    def __init__(
        self,
        *,
        timeout: float = _TIMEOUT_SECONDS,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self._timeout = timeout
        self._client_factory = client_factory or self._open_client

    def _open_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)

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
            require_http_url(url, https_only=False)
        except DeliveryError:
            raise DeliveryError("Invalid channel config", retryable=False) from None
        try:
            async with self._client_factory() as client:
                response = await client.request(method, url, json=json, headers=headers)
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
