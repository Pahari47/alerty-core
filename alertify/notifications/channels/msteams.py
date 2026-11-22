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
    response = await transport.request("POST", url, json=_payload(message))
    raise_for_status(response.status_code)


def _payload(message: ChannelMessage) -> dict[str, Any]:
    """Test stays one TextBlock. A real alert uses a title, facts, and a link."""
    if message.kind == "test":
        return _card([_block(message.text)])
    body: list[dict[str, Any]] = [
        _block(
            message.subject,
            weight="Bolder",
            color="Attention" if message.kind == "down" else "Good",
        )
    ]
    facts = _facts(message)
    if facts:
        body.append({"type": "FactSet", "facts": facts})
    body.extend(_detail_blocks(message))
    actions = None
    if message.monitor_url:
        actions = [
            {"type": "Action.OpenUrl", "title": "Open monitor", "url": message.monitor_url}
        ]
    return _card(body, actions)


def _facts(message: ChannelMessage) -> list[dict[str, str]]:
    facts: list[dict[str, str]] = []
    if message.project_name:
        facts.append({"title": "Project", "value": message.project_name})
    if message.occurred_stamp:
        facts.append({"title": "Time", "value": message.occurred_stamp})
    if message.kind == "recovered" and message.down_for:
        facts.append({"title": "Down for", "value": message.down_for})
    return facts


def _detail_blocks(message: ChannelMessage) -> list[dict[str, Any]]:
    """Runbook and ping body. Their joined text stays within 20000 characters."""
    parts: list[str] = []
    if message.description:
        parts.append(f"Runbook: {message.description}")
    if message.body:
        parts.append(message.body)
    if not parts:
        return []
    joined = "\n\n".join(parts)
    if len(joined) > _TEXT_LIMIT:
        joined = joined[:_TEXT_LIMIT]
    if len(parts) == 2 and joined.startswith(parts[0]):
        blocks = [_block(parts[0])]
        rest = joined[len(parts[0]) :]
        if rest.startswith("\n\n"):
            rest = rest[2:]
        if rest:
            blocks.append(_block(rest))
        return blocks
    return [_block(joined)]


def _block(text: str, *, weight: str | None = None, color: str | None = None) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "TextBlock", "text": text, "wrap": True}
    if weight is not None:
        block["weight"] = weight
    if color is not None:
        block["color"] = color
    return block


def _card(body: list[dict[str, Any]], actions: list[dict[str, str]] | None = None) -> dict[str, Any]:
    content: dict[str, Any] = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": body,
    }
    if actions:
        content["actions"] = actions
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": content,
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
