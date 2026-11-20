"""Telegram bot connect. The sender does not import this package."""

from alertify.telegram.client import TelegramClient, default_telegram_client
from alertify.telegram.errors import (
    TelegramLinkExpired,
    TelegramNotConfigured,
    TelegramProjectMissing,
    TelegramReplyFailed,
)
from alertify.telegram.runtime import register_webhook, start_telegram_bot
from alertify.telegram.service import bot_username, connect_channel, pending_chat
from alertify.telegram.updates import accept_update, secret_matches

__all__ = [
    "TelegramClient",
    "TelegramLinkExpired",
    "TelegramNotConfigured",
    "TelegramProjectMissing",
    "TelegramReplyFailed",
    "accept_update",
    "bot_username",
    "connect_channel",
    "default_telegram_client",
    "pending_chat",
    "register_webhook",
    "secret_matches",
    "start_telegram_bot",
]
