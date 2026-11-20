"""Register the webhook, or poll, from the API process only.

The offset lives in memory on the poller. The worker and the forwarder do
not construct one. A failed registration is one log line and does not raise.
The bot token and the webhook secret are not written to that line.
"""

import asyncio
import logging
from typing import Any

from alertify.config import settings
from alertify.telegram.client import TelegramClient, TelegramHttpResult
from alertify.telegram.errors import TelegramReplyFailed
from alertify.telegram.updates import accept_update

logger = logging.getLogger(__name__)

_POLL_TIMEOUT_SECONDS = 1
_ALLOWED_UPDATES = ["message", "channel_post"]
_REGISTER_FAILED = "Telegram webhook registration failed"
_CLEAR_FAILED = "Telegram webhook removal failed"
_POLL_FAILED = "Telegram update poll failed"


class TelegramPoller:
    """``getUpdates`` for this process. The next offset is kept in memory."""

    def __init__(self, client: TelegramClient) -> None:
        self._client = client
        self._offset: int | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopped = False

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopped = True
        task = self._task
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def poll_once(self) -> bool:
        """Fetch one batch. Return True when the caller should wait and retry.

        A reply that fails leaves the offset where it is, so that update is
        fetched again. An empty batch advances nothing and returns False.
        """
        payload: dict[str, Any] = {
            "timeout": _POLL_TIMEOUT_SECONDS,
            "allowed_updates": list(_ALLOWED_UPDATES),
        }
        if self._offset is not None:
            payload["offset"] = self._offset
        result = await self._client.post(
            settings.telegram_bot_token.strip(),
            "getUpdates",
            payload,
        )
        updates = _update_list(result)
        if updates is None:
            return True
        for update in updates:
            try:
                await accept_update(update, self._client)
            except TelegramReplyFailed:
                return True
            update_id = update.get("update_id") if isinstance(update, dict) else None
            if isinstance(update_id, int) and not isinstance(update_id, bool) and update_id >= 0:
                self._offset = update_id + 1
        return False

    async def _loop(self) -> None:
        while not self._stopped:
            try:
                failed = await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(_POLL_FAILED)
                failed = True
            if failed and not self._stopped:
                await asyncio.sleep(1)


async def register_webhook(client: TelegramClient) -> None:
    """Call ``setWebhook`` when a URL is configured. Never raises."""
    url = settings.telegram_webhook_url.strip()
    if not url:
        return
    token = settings.telegram_bot_token.strip()
    if not token:
        logger.warning(_REGISTER_FAILED)
        return
    try:
        result = await client.post(
            token,
            "setWebhook",
            {
                "url": url,
                "secret_token": settings.telegram_webhook_secret,
                "allowed_updates": list(_ALLOWED_UPDATES),
            },
        )
    except Exception:
        logger.warning(_REGISTER_FAILED)
        return
    if not _accepted(result):
        logger.warning(_REGISTER_FAILED)


async def clear_webhook(client: TelegramClient) -> None:
    """Remove a webhook left from an earlier URL so polling can run.

    Pending updates stay, so a ``/start`` sent before the switch is still
    delivered. Never raises, and does not log the token.
    """
    token = settings.telegram_bot_token.strip()
    if not token:
        return
    try:
        result = await client.post(token, "deleteWebhook", {"drop_pending_updates": False})
    except Exception:
        logger.warning(_CLEAR_FAILED)
        return
    if not _accepted(result):
        logger.warning(_CLEAR_FAILED)


async def start_telegram_bot(client: TelegramClient) -> TelegramPoller | None:
    """Register the webhook, or start polling when no webhook URL is set.

    A configured webhook URL does not poll, even when registration fails.
    An empty token and an empty URL do nothing. An empty URL with a token
    removes any webhook Telegram still has, then polls. The returned poller
    is running; the caller stops it on shutdown.
    """
    if settings.telegram_webhook_url.strip():
        await register_webhook(client)
        return None
    if not settings.telegram_bot_token.strip():
        return None
    await clear_webhook(client)
    poller = TelegramPoller(client)
    poller.start()
    return poller


def _update_list(result: TelegramHttpResult) -> list[object] | None:
    if not _accepted(result) or not isinstance(result.body, dict):
        return None
    updates = result.body.get("result")
    if not isinstance(updates, list):
        return None
    return updates


def _accepted(result: TelegramHttpResult) -> bool:
    if result.status_code < 200 or result.status_code >= 300:
        return False
    if isinstance(result.body, dict) and result.body.get("ok") is False:
        return False
    return True
