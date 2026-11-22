"""Post the alert text to a Slack incoming webhook."""

from typing import Any

from alertify.db.models.delivery import Channel
from alertify.notifications.channels._url import require_http_url
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport, raise_for_status

# A header block holds 150 characters. A section block holds 3000. Keep the
# start. An ellipsis would itself have to fit, so the cut adds nothing.
_HEADER_LIMIT = 150
_SECTION_LIMIT = 3000
_DOWN = "#C0392B"
_RECOVERED = "#217646"


async def send(message: ChannelMessage, channel: Channel, transport: Transport) -> None:
    url = _webhook_url(channel.config)
    response = await transport.request("POST", url, json=_payload(message))
    raise_for_status(response.status_code)


def _payload(message: ChannelMessage) -> dict[str, Any]:
    """Test stays the one text field. A real alert is one attachment."""
    if message.kind == "test":
        return {"text": message.text}
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": _clip(message.subject, _HEADER_LIMIT)},
        }
    ]
    fields = _fields(message)
    if fields:
        blocks.append({"type": "section", "fields": fields})
    if message.description:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": _clip(f"Runbook: {message.description}", _SECTION_LIMIT),
                },
            }
        )
    if message.body:
        blocks.append(
            {
                "type": "section",
                "text": {"type": "plain_text", "text": _clip(message.body, _SECTION_LIMIT)},
            }
        )
    if message.monitor_url:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Open monitor"},
                        "url": message.monitor_url,
                    }
                ],
            }
        )
    return {
        "text": message.subject,
        "attachments": [
            {
                "color": _DOWN if message.kind == "down" else _RECOVERED,
                "blocks": blocks,
            }
        ],
    }


def _fields(message: ChannelMessage) -> list[dict[str, str]]:
    rows: list[tuple[str, str]] = []
    if message.project_name:
        rows.append(("Project", message.project_name))
    if message.occurred_stamp:
        rows.append(("Time", message.occurred_stamp))
    if message.kind == "recovered" and message.down_for:
        rows.append(("Down for", message.down_for))
    return [{"type": "mrkdwn", "text": f"*{label}:*\n{value}"} for label, value in rows]


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit]


def _webhook_url(config: object) -> str:
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    return require_http_url(config.get("webhook_url"), https_only=True)


def stored_config(config: object) -> dict[str, str]:
    """Slack config to save. The URL check is the one ``send`` uses."""
    return {"webhook_url": _webhook_url(config)}
