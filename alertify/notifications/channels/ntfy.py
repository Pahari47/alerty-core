"""Publish the alert text to an ntfy topic."""

import re
from typing import Any
from urllib.parse import urlsplit

from alertify.db.models.delivery import Channel
from alertify.notifications.channels._url import require_http_url
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport, raise_for_status

# ntfy's default message limit is 4096 bytes. Keep the start. An ellipsis
# would itself have to fit inside that limit, so the cut stops on a code
# point and adds nothing.
_MESSAGE_LIMIT = 4096
_TOPIC = re.compile(r"^[-_A-Za-z0-9]{1,64}$")


async def send(message: ChannelMessage, channel: Channel, transport: Transport) -> None:
    server_url, topic, token = _destination(channel.config)
    headers = None
    if token is not None:
        headers = {"Authorization": f"Bearer {token}"}
    payload: dict[str, Any] = {
        "title": message.subject,
        "message": _fit_message(message.text),
    }
    if message.kind == "down":
        payload["priority"] = 5
    elif message.kind == "recovered":
        payload["priority"] = 3
    if message.monitor_url:
        payload["click"] = message.monitor_url
    response = await transport.request(
        "POST",
        f"{server_url}/{topic}",
        json=payload,
        headers=headers,
    )
    raise_for_status(response.status_code)


def _fit_message(text: str) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= _MESSAGE_LIMIT:
        return text
    cut = encoded[:_MESSAGE_LIMIT]
    while cut:
        try:
            return cut.decode("utf-8")
        except UnicodeDecodeError:
            cut = cut[:-1]
    return ""


def _destination(config: object) -> tuple[str, str, str | None]:
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    return _server_url(config.get("server_url")), _topic(config.get("topic")), _token(config)


def _server_url(value: object) -> str:
    if not isinstance(value, str):
        raise DeliveryError("Invalid channel config", retryable=False)
    raw = value.strip()
    if not raw or any(character.isspace() for character in raw) or "?" in raw or "#" in raw:
        raise DeliveryError("Invalid channel config", retryable=False)
    try:
        parsed = urlsplit(raw)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise DeliveryError("Invalid channel config", retryable=False) from None
    if parsed.scheme not in ("http", "https") or not hostname:
        raise DeliveryError("Invalid channel config", retryable=False)
    if port is not None and not 0 <= port <= 65535:
        raise DeliveryError("Invalid channel config", retryable=False)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise DeliveryError("Invalid channel config", retryable=False)
    if parsed.path not in ("", "/"):
        raise DeliveryError("Invalid channel config", retryable=False)
    if raw.endswith("/"):
        raw = raw[:-1]
    return require_http_url(raw, https_only=False)


def _topic(value: object) -> str:
    if not isinstance(value, str):
        raise DeliveryError("Invalid channel config", retryable=False)
    topic = value.strip()
    if _TOPIC.fullmatch(topic) is None:
        raise DeliveryError("Invalid channel config", retryable=False)
    return topic


def _token(config: dict[str, object]) -> str | None:
    if "token" not in config:
        return None
    token = config.get("token")
    if token is None:
        return None
    if not isinstance(token, str):
        raise DeliveryError("Invalid channel config", retryable=False)
    if token.strip() == "":
        return None
    if any(character.isspace() for character in token):
        raise DeliveryError("Invalid channel config", retryable=False)
    return token


def stored_config(config: object) -> dict[str, str]:
    """ntfy config to save. The checks are the ones ``send`` uses.

    A missing, null, or blank token is omitted. A token is stored only when
    it is one string with no whitespace.
    """
    server_url, topic, token = _destination(config)
    stored = {"server_url": server_url, "topic": topic}
    if token is not None:
        stored["token"] = token
    return stored
