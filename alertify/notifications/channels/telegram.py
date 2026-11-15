"""Post the alert text to a Telegram chat. The request URL is never logged."""

from alertify.db.models.delivery import Channel
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport, raise_for_status


async def send(message: ChannelMessage, channel: Channel, transport: Transport) -> None:
    token, chat_id = _destination(channel.config)
    response = await transport.request(
        "POST",
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": message.text},
    )
    raise_for_status(response.status_code)


def _destination(config: object) -> tuple[str, str]:
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    token = config.get("bot_token")
    chat_id = config.get("chat_id")
    if not isinstance(token, str) or not token.strip():
        raise DeliveryError("Invalid channel config", retryable=False)
    if not isinstance(chat_id, str) or not chat_id.strip():
        raise DeliveryError("Invalid channel config", retryable=False)
    return token.strip(), chat_id.strip()


def stored_config(config: object) -> dict[str, str]:
    """Telegram config to save. The token and chat checks are the ones ``send`` uses."""
    token, chat_id = _destination(config)
    return {"bot_token": token, "chat_id": chat_id}
