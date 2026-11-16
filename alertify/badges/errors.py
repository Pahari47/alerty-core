"""Badge failures a route can turn into an HTTP response."""


class BadgeNotFound(Exception):
    """No badge uses this token. The message does not include the token."""

    def __init__(self) -> None:
        super().__init__("Badge not found")
