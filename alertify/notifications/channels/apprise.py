"""Send an alert through one Apprise URL.

The URL is not an HTTP URL. Apprise accepts it when ``add`` does. This
module never logs the URL, and it silences Apprise's own logger for the
add and notify calls so a rejected URL cannot land in a log line.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from apprise import Apprise

from alertify.db.models.delivery import Channel
from alertify.notifications.channels._url import require_apprise_url
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport

_INVALID = "Invalid channel config"
_NOTIFY_FAILED = "Apprise notification failed"


class _DropApprise(logging.Filter):
    """Reject records emitted by the Apprise library."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.name != "apprise" and not record.name.startswith("apprise.")


async def send(message: ChannelMessage, channel: Channel, transport: Transport) -> None:
    """Deliver the alert. ``transport`` is unused; Apprise sends it itself.

    A URL Apprise will not add, and a notify call that returns false, are
    both permanent. Apprise does not report an HTTP status.
    """
    del transport
    service = _load(_url(channel.config))
    try:
        with _silence_apprise():
            delivered = service.notify(title=message.subject, body=message.text)
    except Exception:
        raise DeliveryError(_NOTIFY_FAILED, retryable=False) from None
    if not delivered:
        raise DeliveryError(_NOTIFY_FAILED, retryable=False)


def stored_config(config: object) -> dict[str, str]:
    """Apprise config to save. Only a URL the library can add is stored."""
    url = _url(config)
    _load(url)
    return {"url": url}


def _url(config: object) -> str:
    if not isinstance(config, dict):
        raise DeliveryError(_INVALID, retryable=False)
    raw = config.get("url")
    if not isinstance(raw, str):
        raise DeliveryError(_INVALID, retryable=False)
    stripped = raw.strip()
    if not stripped:
        raise DeliveryError(_INVALID, retryable=False)
    return stripped


def _load(url: str) -> Apprise:
    """Return an instance that accepted ``url``. A refusal is permanent.

    A local scheme, or a host that is not a public address, is rejected
    before Apprise sees the URL. The URL is not logged.
    """
    require_apprise_url(url)
    service = Apprise()
    try:
        with _silence_apprise():
            added = service.add(url)
    except Exception:
        raise DeliveryError(_INVALID, retryable=False) from None
    if added is False:
        raise DeliveryError(_INVALID, retryable=False)
    return service


@contextmanager
def _silence_apprise() -> Iterator[None]:
    """Stop the Apprise logger, and its children, for this call."""
    drop = _DropApprise()
    handlers = _handlers()
    for handler in handlers:
        handler.addFilter(drop)
    logger = logging.getLogger("apprise")
    saved = (logger.disabled, logger.level, logger.propagate)
    logger.disabled = True
    logger.setLevel(logging.CRITICAL + 1)
    logger.propagate = False
    children: list[tuple[logging.Logger, bool, int, bool]] = []
    for name, candidate in list(logging.Logger.manager.loggerDict.items()):
        if isinstance(candidate, logging.Logger) and name.startswith("apprise."):
            children.append((candidate, candidate.disabled, candidate.level, candidate.propagate))
            candidate.disabled = True
            candidate.setLevel(logging.CRITICAL + 1)
            candidate.propagate = False
    try:
        yield
    finally:
        logger.disabled, logger.level, logger.propagate = saved
        for candidate, disabled, level, propagate in children:
            candidate.disabled = disabled
            candidate.setLevel(level)
            candidate.propagate = propagate
        for handler in handlers:
            handler.removeFilter(drop)


def _handlers() -> list[logging.Handler]:
    seen: set[int] = set()
    found: list[logging.Handler] = []
    loggers: list[logging.Logger] = [logging.getLogger()]
    for candidate in logging.Logger.manager.loggerDict.values():
        if isinstance(candidate, logging.Logger):
            loggers.append(candidate)
    for logger in loggers:
        for handler in logger.handlers:
            if id(handler) in seen:
                continue
            seen.add(id(handler))
            found.append(handler)
    return found
