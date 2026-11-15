"""POST the alert as JSON. A non-empty secret is sent as a bearer token."""

from alertify.db.models.delivery import Channel
from alertify.notifications.channels._url import require_http_url
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport, raise_for_status


async def send(message: ChannelMessage, channel: Channel, transport: Transport) -> None:
    url, secret = _destination(channel.config)
    headers = None
    if secret:
        headers = {"Authorization": f"Bearer {secret}"}
    response = await transport.request(
        "POST",
        url,
        json=message.webhook_body(),
        headers=headers,
    )
    raise_for_status(response.status_code)


def _destination(config: object) -> tuple[str, str | None]:
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    url = require_http_url(config.get("url"), https_only=False)
    if "secret" not in config or config.get("secret") in (None, ""):
        return url, None
    secret = config.get("secret")
    if not isinstance(secret, str):
        raise DeliveryError("Invalid channel config", retryable=False)
    return url, secret


def stored_config(config: object) -> dict[str, str]:
    """Webhook config to save. An empty secret is omitted. Checks match ``send``."""
    url, secret = _destination(config)
    stored = {"url": url}
    if secret:
        stored["secret"] = secret
    return stored
