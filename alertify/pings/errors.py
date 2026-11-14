"""Ping failures a route can turn into an HTTP response."""


class PingNotFound(Exception):
    """No monitor has this ping token. The message never includes the token."""

    def __init__(self) -> None:
        super().__init__("Ping token not found")
