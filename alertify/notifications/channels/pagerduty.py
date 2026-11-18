"""Send a PagerDuty Events API v2 trigger or resolve."""

from typing import Any

from alertify.db.models.delivery import Channel
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport, raise_for_status

# Events API v2. The URL is fixed and is not stored on the channel.
_ENQUEUE_URL = "https://events.pagerduty.com/v2/enqueue"
# custom_details.message stays small. Keep the start. An ellipsis would
# itself have to fit inside the limit, so the cut stops on a code point
# and adds nothing.
_MESSAGE_LIMIT = 1024
_KEY_LIMIT = 64


async def send(message: ChannelMessage, channel: Channel, transport: Transport) -> None:
    response = await transport.request(
        "POST",
        _ENQUEUE_URL,
        json=_body(message, channel, _integration_key(channel.config)),
    )
    raise_for_status(response.status_code)


def _body(message: ChannelMessage, channel: Channel, routing_key: str) -> dict[str, Any]:
    action = _event_action(message.kind)
    body: dict[str, Any] = {
        "routing_key": routing_key,
        "event_action": action,
        "dedup_key": _dedup_key(message, channel),
    }
    if action == "trigger":
        body["payload"] = {
            "summary": message.subject,
            "source": "alerty",
            "severity": _severity(message.kind),
            "custom_details": {"message": _fit_message(message.text)},
        }
    return body


def _event_action(kind: str) -> str:
    if kind in ("down", "test"):
        return "trigger"
    if kind == "recovered":
        return "resolve"
    raise DeliveryError("Unsupported event type", retryable=False)


def _severity(kind: str) -> str:
    if kind == "down":
        return "critical"
    if kind == "test":
        return "info"
    raise DeliveryError("Unsupported event type", retryable=False)


def _dedup_key(message: ChannelMessage, channel: Channel) -> str:
    key = message.dedup_key
    if isinstance(key, str):
        return key
    return f"alerty-test-{channel.id}"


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


def _integration_key(config: object) -> str:
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    value = config.get("integration_key")
    if not isinstance(value, str) or not 1 <= len(value) <= _KEY_LIMIT:
        raise DeliveryError("Invalid channel config", retryable=False)
    if any(character.isspace() for character in value):
        raise DeliveryError("Invalid channel config", retryable=False)
    return value


def stored_config(config: object) -> dict[str, str]:
    """PagerDuty config to save. The key check is the one ``send`` uses.

    The integration key is stored and is never written to logs.
    """
    return {"integration_key": _integration_key(config)}
