"""Post alert text to Discord.

A channel with ``channel_id`` is posted by the process bot. A channel with
``webhook_url`` and no channel id keeps the incoming webhook. The bot token
and the webhook URL are never logged.

The snowflake check lives here. Importing ``alertify.discord`` would load
the connect service, which imports ``stored_config`` from this module.
"""

import re
from typing import Any

from alertify.config import settings
from alertify.db.models.delivery import Channel
from alertify.notifications.channels._url import require_http_url
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport, raise_for_status

# Discord rejects content over 2000 characters and an embed description over
# 4096. Keep the start. An ellipsis would itself have to fit inside that
# limit, so the cut adds nothing.
_CONTENT_LIMIT = 2000
_DESCRIPTION_LIMIT = 4096
_DOWN = 0xC0392B
_RECOVERED = 0x217646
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
            json=_payload(message),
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
        json=_payload(message),
        headers={"Authorization": f"Bot {token}"},
    )
    raise_for_status(response.status_code)


def _payload(message: ChannelMessage) -> dict[str, Any]:
    """Test stays one content field. A real alert adds one embed."""
    if message.kind == "test":
        return {"content": _content(message.text)}
    embed: dict[str, Any] = {
        "title": message.subject,
        "color": _DOWN if message.kind == "down" else _RECOVERED,
    }
    description = _description(message)
    if description:
        embed["description"] = _clip(description, _DESCRIPTION_LIMIT)
    fields = _fields(message)
    if fields:
        embed["fields"] = fields
    if message.monitor_url:
        embed["url"] = message.monitor_url
    return {"content": _content(message.subject), "embeds": [embed]}


def _description(message: ChannelMessage) -> str:
    parts: list[str] = []
    if message.description:
        parts.append(f"Runbook: {message.description}")
    if message.body:
        parts.append(f"Last ping:\n{message.body}")
    return "\n\n".join(parts)


def _fields(message: ChannelMessage) -> list[dict[str, Any]]:
    rows: list[tuple[str, str]] = []
    if message.project_name:
        rows.append(("Project", message.project_name))
    if message.occurred_stamp:
        rows.append(("Time", message.occurred_stamp))
    if message.kind == "recovered" and message.down_for:
        rows.append(("Down for", message.down_for))
    return [
        {"name": label, "value": value, "inline": True}
        for label, value in rows
    ]


def _is_snowflake(value: object) -> bool:
    return isinstance(value, str) and _SNOWFLAKE.fullmatch(value) is not None


def _content(text: str) -> str:
    return _clip(text, _CONTENT_LIMIT)


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit]


def _webhook_url(config: object) -> str:
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    return require_http_url(config.get("webhook_url"), https_only=True)
