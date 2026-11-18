"""Post the alert text to a Microsoft Teams incoming webhook."""

from typing import Any

from alertify.db.models.delivery import Channel
from alertify.notifications.channels._url import require_http_url
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport, raise_for_status

# Teams rejects a TextBlock over 20000 characters. Keep the start. An ellipsis
# would itself have to fit inside that limit, so the cut is the first 20000
# characters and nothing more.
_TEXT_LIMIT = 20000


async def send(message: ChannelMessage, channel: Channel, transport: Transport) -> None:
    url = _webhook_url(channel.config)
    response = await transport.request(
        "POST",
        url,
        json=_card(_text(message.text)),
    )
    raise_for_status(response.status_code)


def _text(text: str) -> str:
    if len(text) <= _TEXT_LIMIT:
        return text
    return text[:_TEXT_LIMIT]


def _card(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": [{"type": "TextBlock", "text": text, "wrap": True}],
                },
            }
        ],
    }


def _webhook_url(config: object) -> str:
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    return require_http_url(config.get("webhook_url"), https_only=True)


def stored_config(config: object) -> dict[str, str]:
    """Teams config to save. The URL check is the one ``send`` uses."""
    return {"webhook_url": _webhook_url(config)}
