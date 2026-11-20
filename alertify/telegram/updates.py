"""Turn a Telegram update into a connect-link reply.

``/start`` and ``/start@username`` are the only commands that get a reply.
The reply text contains the connect token, so this module does not log the
update, the text, or the token.
"""

import hmac
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from alertify.config import settings
from alertify.telegram.client import TelegramClient, TelegramHttpResult
from alertify.telegram.errors import TelegramReplyFailed
from alertify.telegram.token import sign_connect_token

_CHAT_ID = re.compile(r"-?[0-9]+")
_TITLE_LIMIT = 200
_TYPE_LIMIT = 32
_LINK_LINE = "Please open this link to complete the Alerty integration:"
_LINK_TAIL = "It stays valid for 24 hours."


@dataclass(frozen=True)
class _Start:
    chat_id: str
    chat_type: str
    chat_title: str
    message_thread_id: str | None


async def accept_update(update: object, client: TelegramClient) -> None:
    """Reply to ``/start``. Any other update returns. A failed reply raises."""
    command = _start_command(update)
    if command is None:
        return
    token = settings.telegram_bot_token.strip()
    if not token:
        raise TelegramReplyFailed
    connect = sign_connect_token(
        chat_id=command.chat_id,
        chat_type=command.chat_type,
        chat_title=command.chat_title,
        message_thread_id=command.message_thread_id,
        secret=settings.auth_secret,
    )
    payload: dict[str, Any] = {
        "chat_id": command.chat_id,
        **reply_message(connect),
    }
    if command.message_thread_id is not None:
        payload["message_thread_id"] = int(command.message_thread_id)
    result = await client.post(token, "sendMessage", payload)
    if not _accepted(result) and "entities" in payload:
        result = await client.post(
            token,
            "sendMessage",
            {key: value for key, value in payload.items() if key != "entities"},
        )
    if not _accepted(result):
        raise TelegramReplyFailed


def reply_text(connect_token: str) -> str:
    """The lines the bot sends. The token is the query value, unlogged.

    A line follows the URL so Telegram's message time cannot stick to it.
    """
    origin = settings.frontend_origin.rstrip("/")
    link = f"{origin}/channels/telegram?connect={connect_token}"
    return f"{_LINK_LINE}\n{link}\n{_LINK_TAIL}"


def reply_message(connect_token: str) -> dict[str, Any]:
    """The reply text, with a text link when Telegram can accept the URL.

    A host without a dot, such as ``localhost``, is rejected by Telegram as
    ``Wrong HTTP URL`` and the message would never send. Those replies stay
    plain text. The text is ASCII, which matches Telegram's UTF-16 offsets.
    """
    text = reply_text(connect_token)
    url = text.split("\n")[1]
    message: dict[str, Any] = {
        "text": text,
        "link_preview_options": {"is_disabled": True},
    }
    if _telegram_can_link(url):
        message["entities"] = [
            {
                "type": "text_link",
                "offset": len(_LINK_LINE) + 1,
                "length": len(url),
                "url": url,
            }
        ]
    return message


def _telegram_can_link(url: str) -> bool:
    """True when the host is a name Telegram will accept as a text link."""
    host = urlsplit(url).hostname or ""
    return "." in host and not host.replace(".", "").isdigit()


def secret_matches(provided: object, expected: str) -> bool:
    """True when the header equals the configured secret.

    An empty server secret never matches. ``compare_digest`` needs two
    strings; a missing header is compared as empty and fails.
    """
    if not expected:
        return False
    candidate = provided if isinstance(provided, str) else ""
    if len(candidate) != len(expected):
        return False
    return hmac.compare_digest(candidate, expected)


def _accepted(result: TelegramHttpResult) -> bool:
    if result.status_code < 200 or result.status_code >= 300:
        return False
    if isinstance(result.body, dict) and result.body.get("ok") is False:
        return False
    return True


def _start_command(update: object) -> _Start | None:
    if not isinstance(update, dict):
        return None
    post = _post(update)
    if post is None or not _is_start(post.get("text")):
        return None
    chat = post.get("chat")
    if not isinstance(chat, dict):
        return None
    chat_id = _chat_id(chat.get("id"))
    chat_type = _chat_type(chat.get("type"))
    if chat_id is None or chat_type is None:
        return None
    return _Start(
        chat_id=chat_id,
        chat_type=chat_type,
        chat_title=_title(chat, post),
        message_thread_id=_thread_id(post.get("message_thread_id")),
    )


def _post(update: dict[str, Any]) -> dict[str, Any] | None:
    message = update.get("message")
    if isinstance(message, dict):
        return message
    channel_post = update.get("channel_post")
    if isinstance(channel_post, dict):
        return channel_post
    return None


def _is_start(text: object) -> bool:
    if not isinstance(text, str):
        return False
    parts = text.strip().split()
    if not parts:
        return False
    command = parts[0]
    if command == "/start":
        return True
    name, separator, mentioned = command.partition("@")
    if separator != "@" or name != "/start" or not mentioned:
        return False
    expected = settings.telegram_bot_username.strip().lstrip("@").casefold()
    if not expected:
        return False
    return mentioned.casefold() == expected


def _chat_id(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        return None
    if _CHAT_ID.fullmatch(text) is None:
        return None
    return text


def _chat_type(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > _TYPE_LIMIT:
        return None
    return cleaned


def _thread_id(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return str(value)


def _title(chat: dict[str, Any], post: dict[str, Any]) -> str:
    if chat.get("type") == "private":
        title = _person(chat)
    else:
        raw = chat.get("title")
        title = raw.strip() if isinstance(raw, str) else ""
    title = _clip(title) or "Telegram"
    topic = _topic_name(post)
    if topic is None:
        return title
    combined = _clip(f"{title} · {topic}")
    return combined or "Telegram"


def _person(chat: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("first_name", "last_name"):
        value = chat.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    if parts:
        return " ".join(parts)
    username = chat.get("username")
    if isinstance(username, str) and username.strip():
        return username.strip()
    return ""


def _topic_name(post: dict[str, Any]) -> str | None:
    reply = post.get("reply_to_message")
    if not isinstance(reply, dict):
        return None
    created = reply.get("forum_topic_created")
    if not isinstance(created, dict):
        return None
    name = created.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    return name.strip()


def _clip(value: str) -> str:
    return value.strip()[:_TITLE_LIMIT].strip()
