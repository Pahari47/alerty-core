"""Post the alert text to a Telegram chat. The request URL is never logged.

A legacy row stores ``bot_token`` and ``chat_id`` and sends with that token.
A connected row has no bot token and sends with ``TELEGRAM_BOT_TOKEN``.
This module does not import ``alertify.telegram``. That package imports the
helpers here, and the worker imports this sender.
"""

import re
import uuid
from typing import Any

from alertify.config import settings
from alertify.db.models.delivery import Channel
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport, raise_for_status

# Telegram rejects text over 4096 characters. Keep the start.
_TEXT_LIMIT = 4096
_CHAT_ID = re.compile(r"-?[0-9]+")
_THREAD_ID = re.compile(r"[1-9][0-9]*")
_API = "https://api.telegram.org/bot{token}/sendMessage"


async def send(message: ChannelMessage, channel: Channel, transport: Transport) -> None:
    token, payload = _request(channel.config, _clip(message.text))
    response = await transport.request("POST", _API.format(token=token), json=payload)
    raise_for_status(response.status_code)


def stored_config(config: object) -> dict[str, str]:
    """Legacy bot token and chat id. Both a token and a project id store nothing."""
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    if _has_bot_token(config) and _has_project_id(config):
        raise DeliveryError("Invalid channel config", retryable=False)
    token, chat_id = _legacy_destination(config)
    return {"bot_token": token, "chat_id": chat_id}


def connected_config(
    *,
    chat_id: str,
    chat_title: str,
    chat_type: str,
    project_id: str,
    message_thread_id: str | None,
) -> dict[str, str]:
    """Connected chat to save. The process bot token is not included."""
    if _CHAT_ID.fullmatch(chat_id) is None:
        raise DeliveryError("Invalid channel config", retryable=False)
    title = chat_title.strip() if isinstance(chat_title, str) else ""
    kind = chat_type.strip() if isinstance(chat_type, str) else ""
    if not title or len(title) > 200 or not kind or len(kind) > 32:
        raise DeliveryError("Invalid channel config", retryable=False)
    try:
        canonical_project = str(uuid.UUID(project_id))
    except (ValueError, TypeError, AttributeError):
        raise DeliveryError("Invalid channel config", retryable=False) from None
    stored = {
        "chat_id": chat_id,
        "chat_title": title,
        "chat_type": kind,
        "project_id": canonical_project,
    }
    if message_thread_id is not None:
        if _THREAD_ID.fullmatch(message_thread_id) is None:
            raise DeliveryError("Invalid channel config", retryable=False)
        stored["message_thread_id"] = message_thread_id
    return stored


def _request(config: object, text: str) -> tuple[str, dict[str, Any]]:
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    if _has_bot_token(config) and _has_project_id(config):
        raise DeliveryError("Invalid channel config", retryable=False)
    if _has_bot_token(config):
        token, chat_id = _legacy_destination(config)
        return token, {"chat_id": chat_id, "text": text}
    if not _has_project_id(config):
        raise DeliveryError("Invalid channel config", retryable=False)
    token, chat_id, thread_id = _connected_destination(config)
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if thread_id is not None:
        payload["message_thread_id"] = thread_id
    return token, payload


def _legacy_destination(config: dict[str, Any]) -> tuple[str, str]:
    token = config.get("bot_token")
    chat_id = config.get("chat_id")
    if not isinstance(token, str) or not token.strip():
        raise DeliveryError("Invalid channel config", retryable=False)
    if not isinstance(chat_id, str) or not chat_id.strip():
        raise DeliveryError("Invalid channel config", retryable=False)
    return token.strip(), chat_id.strip()


def _connected_destination(config: dict[str, Any]) -> tuple[str, str, int | None]:
    chat_id = config.get("chat_id")
    if not isinstance(chat_id, str) or _CHAT_ID.fullmatch(chat_id) is None:
        raise DeliveryError("Invalid channel config", retryable=False)
    thread_id = _thread_id(config)
    token = settings.telegram_bot_token.strip()
    if not token:
        raise DeliveryError("Telegram is not configured", retryable=False)
    return token, chat_id, thread_id


def _thread_id(config: dict[str, Any]) -> int | None:
    if "message_thread_id" not in config:
        return None
    value = config.get("message_thread_id")
    if not isinstance(value, str) or _THREAD_ID.fullmatch(value) is None:
        raise DeliveryError("Invalid channel config", retryable=False)
    return int(value)


def _has_bot_token(config: dict[str, Any]) -> bool:
    value = config.get("bot_token")
    return isinstance(value, str) and bool(value.strip())


def _has_project_id(config: dict[str, Any]) -> bool:
    if "project_id" not in config:
        return False
    value = config["project_id"]
    if value is None:
        return False
    if isinstance(value, str) and not value.strip():
        return False
    return True


def _clip(text: str) -> str:
    if len(text) <= _TEXT_LIMIT:
        return text
    return text[:_TEXT_LIMIT]
