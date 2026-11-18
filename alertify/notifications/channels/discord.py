"""Post the alert text to a Discord incoming webhook."""

from alertify.db.models.delivery import Channel
from alertify.notifications.channels._url import require_http_url
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport, raise_for_status

# Discord rejects content over 2000 characters. Keep the start. An ellipsis
# would itself have to fit inside that limit, so the cut is the first 2000
# characters and nothing more.
_CONTENT_LIMIT = 2000


async def send(message: ChannelMessage, channel: Channel, transport: Transport) -> None:
    url = _webhook_url(channel.config)
    response = await transport.request(
        "POST",
        url,
        json={"content": _content(message.text)},
    )
    raise_for_status(response.status_code)


def _content(text: str) -> str:
    if len(text) <= _CONTENT_LIMIT:
        return text
    return text[:_CONTENT_LIMIT]


def _webhook_url(config: object) -> str:
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    return require_http_url(config.get("webhook_url"), https_only=True)


def stored_config(config: object) -> dict[str, str]:
    """Discord config to save. The URL check is the one ``send`` uses."""
    return {"webhook_url": _webhook_url(config)}
