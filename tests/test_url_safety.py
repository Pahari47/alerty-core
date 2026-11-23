"""Public-address checks for channel URLs. Tests pass a resolver and do not use DNS."""

from __future__ import annotations

import pytest

from alertify.notifications.channels._url import require_apprise_url, require_http_url
from alertify.notifications.channels.apprise import stored_config as apprise_config
from alertify.notifications.channels.ntfy import stored_config as ntfy_config
from alertify.notifications.channels.slack import stored_config as slack_config
from alertify.notifications.channels.webhook import stored_config as webhook_config
from alertify.notifications.errors import DeliveryError
from alertify.notifications.transport import HttpxSmtpTransport

_PRIVATE = (
    "http://127.0.0.1/",
    "http://127.0.0.1/secret",
    "http://169.254.169.254/",
    "http://localhost/",
    "http://localhost:9/latest",
    "http://10.0.0.1/",
    "https://user:pass@hooks.slack.com/services/T/B/x",
)


def _public(host: str) -> list[str]:
    return ["1.1.1.1"]


def test_private_and_userinfo_urls_are_rejected_without_echoing_them() -> None:
    for url in _PRIVATE:
        with pytest.raises(DeliveryError, match="^Invalid channel config$") as raised:
            require_http_url(url, https_only=False, resolve=_public)
        assert url not in str(raised.value)
        assert raised.value.retryable is False
        with pytest.raises(DeliveryError, match="^Invalid channel config$"):
            webhook_config({"url": url})


def test_a_public_https_url_is_stored() -> None:
    url = "https://hooks.slack.com/services/T00/B00/secret"
    assert require_http_url(url, https_only=True, resolve=_public) == url
    assert slack_config({"webhook_url": url}) == {"webhook_url": url}
    assert ntfy_config({"server_url": "https://ntfy.sh", "topic": "alerts"}) == {
        "server_url": "https://ntfy.sh",
        "topic": "alerts",
    }


def test_dns_to_a_private_address_or_a_lookup_failure_is_rejected() -> None:
    def private(host: str) -> list[str]:
        assert host == "evil.example"
        return ["169.254.169.254", "1.1.1.1"]

    with pytest.raises(DeliveryError, match="^Invalid channel config$") as raised:
        require_http_url("https://evil.example/hook", https_only=True, resolve=private)
    assert "evil.example" not in str(raised.value)
    assert "169.254.169.254" not in str(raised.value)

    def missing(host: str) -> list[str]:
        raise OSError("lookup failed")

    with pytest.raises(DeliveryError, match="^Invalid channel config$") as raised:
        require_http_url("https://missing.example/hook", https_only=True, resolve=missing)
    assert "missing.example" not in str(raised.value)


def test_apprise_rejects_local_schemes_and_a_private_host(monkeypatch: pytest.MonkeyPatch) -> None:
    for url in ("file:///tmp/secret", "dbus://", "syslog://", "windows://toast"):
        with pytest.raises(DeliveryError, match="^Invalid channel config$") as raised:
            require_apprise_url(url, resolve=_public)
        assert url not in str(raised.value)
        with pytest.raises(DeliveryError, match="^Invalid channel config$"):
            apprise_config({"url": url})

    monkeypatch.setattr(
        "alertify.notifications.channels._url.resolver",
        lambda host: ["10.0.0.1"],
    )
    with pytest.raises(DeliveryError, match="^Invalid channel config$") as raised:
        apprise_config({"url": "jsons://alerts.example/hook"})
    assert "alerts.example" not in str(raised.value)

    monkeypatch.setattr(
        "alertify.notifications.channels._url.resolver",
        lambda host: ["1.1.1.1"],
    )

    class _FakeApprise:
        def add(self, services: str) -> bool:
            return True

    monkeypatch.setattr("alertify.notifications.channels.apprise.Apprise", _FakeApprise)
    assert apprise_config({"url": "signal://secret-apprise-token"}) == {
        "url": "signal://secret-apprise-token"
    }


async def test_transport_checks_the_address_again_before_the_request() -> None:
    opened: list[str] = []

    class _Client:
        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def request(self, method: str, url: str, **kwargs: object) -> object:
            opened.append(url)

            class _Response:
                status_code = 204

            return _Response()

    transport = HttpxSmtpTransport(client_factory=_Client)
    with pytest.raises(DeliveryError, match="^Invalid channel config$") as raised:
        await transport.request("POST", "http://10.0.0.1/hook", json={"text": "hi"})
    assert raised.value.retryable is False
    assert opened == []
    await transport.request("POST", "https://ops.example/hook", json={"text": "hi"})
    assert opened == ["https://ops.example/hook"]


class _ScriptedStream:
    """A TCP stream that answers one HTTP response and records SNI."""

    def __init__(self) -> None:
        self.sent = bytearray()
        self.sni: str | None = None
        self._inbound = (
            b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        del timeout
        chunk = self._inbound[:max_bytes]
        self._inbound = self._inbound[max_bytes:]
        return chunk

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        del timeout
        self.sent.extend(buffer)

    async def aclose(self) -> None:
        return None

    async def start_tls(
        self,
        ssl_context: object,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> "_ScriptedStream":
        del ssl_context, timeout
        self.sni = server_hostname
        return self

    def get_extra_info(self, info: str) -> None:
        del info
        return None


def _patch_connect(monkeypatch: pytest.MonkeyPatch, spy: object) -> None:
    import httpcore._backends.anyio as anyio_backend

    monkeypatch.setattr(anyio_backend.AnyIOBackend, "connect_tcp", spy)


async def test_transport_uses_the_first_checked_address_when_dns_would_rebind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookups: list[list[str]] = []

    def resolve(host: str) -> list[str]:
        assert host == "hooks.example"
        if not lookups:
            found = ["1.1.1.1", "8.8.8.8"]
        else:
            found = ["127.0.0.1"]
        lookups.append(found)
        return found

    monkeypatch.setattr("alertify.notifications.channels._url.resolver", resolve)
    stream = _ScriptedStream()
    connected: list[str] = []

    async def spy(
        self: object,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> _ScriptedStream:
        del self, timeout, local_address, socket_options
        connected.append(host)
        assert port == 443
        if host != "1.1.1.1":
            import httpcore

            raise httpcore.ConnectError("refused")
        return stream

    _patch_connect(monkeypatch, spy)
    url = "https://hooks.example/hook"
    transport = HttpxSmtpTransport(timeout=2.0)
    response = await transport.request("POST", url, json={"text": "hi"})
    assert response.status_code == 204
    assert lookups == [["1.1.1.1", "8.8.8.8"]]
    assert connected == ["1.1.1.1"]
    assert stream.sni == "hooks.example"
    sent = bytes(stream.sent).lower()
    assert b"host: hooks.example" in sent
    assert b"1.1.1.1" not in sent
    assert b"127.0.0.1" not in sent
    assert url.encode() not in sent


async def test_transport_tries_checked_addresses_in_order_for_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpcore

    lookups: list[list[str]] = []

    def resolve(host: str) -> list[str]:
        assert host == "alerts.example"
        found = ["1.1.1.1", "8.8.8.8"]
        lookups.append(found)
        return found

    monkeypatch.setattr("alertify.notifications.channels._url.resolver", resolve)
    stream = _ScriptedStream()
    connected: list[str] = []

    async def spy(
        self: object,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> _ScriptedStream:
        del self, timeout, local_address, socket_options
        connected.append(host)
        assert port == 80
        if host == "8.8.8.8":
            return stream
        raise httpcore.ConnectError("refused")

    _patch_connect(monkeypatch, spy)
    url = "http://alerts.example/hook"
    transport = HttpxSmtpTransport(timeout=2.0)
    response = await transport.request("POST", url, json={"text": "hi"})
    assert response.status_code == 204
    assert lookups == [["1.1.1.1", "8.8.8.8"]]
    assert connected == ["1.1.1.1", "8.8.8.8"]
    assert stream.sni is None
    sent = bytes(stream.sent).lower()
    assert b"host: alerts.example" in sent
    assert b"8.8.8.8" not in sent
    assert url.encode() not in sent

    async def refuse(
        self: object,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> _ScriptedStream:
        del self, port, timeout, local_address, socket_options
        connected.append(host)
        raise httpcore.ConnectError(url)

    _patch_connect(monkeypatch, refuse)
    with pytest.raises(DeliveryError, match="^Connection failed$") as raised:
        await transport.request("POST", url, json={"text": "hi"})
    assert raised.value.retryable is True
    assert url not in str(raised.value)
    assert "alerts.example" not in str(raised.value)
    assert "1.1.1.1" not in str(raised.value)
    assert "8.8.8.8" not in str(raised.value)
    assert connected[-2:] == ["1.1.1.1", "8.8.8.8"]
    assert "10.0.0.1" not in connected
    assert len(lookups) == 2
