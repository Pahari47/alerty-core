"""Post alert text to Discord.

A channel with ``channel_id`` is posted by the process bot. A channel with
``webhook_url`` and no channel id keeps the incoming webhook. The bot token
and the webhook URL are never logged.

The snowflake check lives here. Importing ``alertify.discord`` would load
the connect service, which imports ``stored_config`` from this module.
"""

import re

from alertify.config import settings
from alertify.db.models.delivery import Channel
from alertify.notifications.channels._url import require_http_url
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport, raise_for_status

# Discord rejects content over 2000 characters. Keep the start. An ellipsis
# would itself have to fit inside that limit, so the cut is the first 2000
# characters and nothing more.
_CONTENT_LIMIT = 2000
_MESSAGES = "https://discord.com/api/v10/channels/{channel_id}/messages"
_SNOWFLAKE = re.compile(r"[0-9]{17,20}")


async def send(message: ChannelMessage, channel: Channel, transport: Transport) -> None:
    config = channel.config
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    channel_id = config.get("channel_id")
    if isinstance(channel_id, str) and channel_id:
        await _send_bot(message, channel_id, transport)
        return
    if "webhook_url" in config:
        response = await transport.request(
            "POST",
            _webhook_url(config),
            json={"content": _content(message.text)},
        )
        raise_for_status(response.status_code)
        return
    raise DeliveryError("Invalid channel config", retryable=False)


def stored_config(config: object) -> dict[str, str]:
    """Legacy webhook config. The URL check is the one ``send`` uses."""
    return {"webhook_url": _webhook_url(config)}


async def _send_bot(message: ChannelMessage, channel_id: str, transport: Transport) -> None:
    if not _is_snowflake(channel_id):
        raise DeliveryError("Invalid channel config", retryable=False)
    token = settings.discord_token
    if not token:
        raise DeliveryError("Discord is not configured", retryable=False)
    response = await transport.request(
        "POST",
        _MESSAGES.format(channel_id=channel_id),
        json={"content": _content(message.text)},
        headers={"Authorization": f"Bot {token}"},
    )
    raise_for_status(response.status_code)


def _is_snowflake(value: object) -> bool:
    return isinstance(value, str) and _SNOWFLAKE.fullmatch(value) is not None


def _content(text: str) -> str:
    if len(text) <= _CONTENT_LIMIT:
        return text
    return text[:_CONTENT_LIMIT]


def _webhook_url(config: object) -> str:
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    return require_http_url(config.get("webhook_url"), https_only=True)
