"""Feedback failures a route can turn into an HTTP response."""


class InvalidFeedback(Exception):
    """The message is missing, blank, or longer than 4000 characters."""

    def __init__(self) -> None:
        super().__init__("Message must be 1 to 4000 characters")
