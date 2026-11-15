"""Channel failures a route can turn into an HTTP response."""


class ChannelNotFound(Exception):
    """No channel with this id exists in the caller's workspace."""

    def __init__(self) -> None:
        super().__init__("Channel not found")


class InvalidChannel(Exception):
    """A channel name, type, config, or enabled flag is not acceptable."""
