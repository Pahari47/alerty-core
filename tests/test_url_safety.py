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
