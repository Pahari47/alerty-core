"""Telegram connect failures a route can turn into an HTTP response."""


class TelegramNotConfigured(Exception):
    """The process bot token or username is empty."""

    def __init__(self) -> None:
        super().__init__("Telegram is not configured")


class TelegramLinkExpired(Exception):
    """The connect token is missing, altered, or past its expiry."""

    def __init__(self) -> None:
        super().__init__("This Telegram link has expired.")


class TelegramProjectMissing(Exception):
    """The project is not in the caller's workspace."""

    def __init__(self) -> None:
        super().__init__("Project is not in this workspace.")


class TelegramReplyFailed(Exception):
    """The bot could not post the connect link. The caller should retry."""
