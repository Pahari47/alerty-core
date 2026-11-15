"""Post the alert text to a Slack incoming webhook."""

from alertify.db.models.delivery import Channel
from alertify.notifications.channels._url import require_http_url
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport, raise_for_status


async def send(message: ChannelMessage, channel: Channel, transport: Transport) -> None:
    url = _webhook_url(channel.config)
    response = await transport.request("POST", url, json={"text": message.text})
    raise_for_status(response.status_code)


def _webhook_url(config: object) -> str:
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    return require_http_url(config.get("webhook_url"), https_only=True)


def stored_config(config: object) -> dict[str, str]:
    """Slack config to save. The URL check is the one ``send`` uses."""
    return {"webhook_url": _webhook_url(config)}
