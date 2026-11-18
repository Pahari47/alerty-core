"""Channel group failures a route can turn into an HTTP response."""


class ChannelGroupNotFound(Exception):
    """No group with this id exists in the caller's workspace."""

    def __init__(self) -> None:
        super().__init__("Channel group not found")


class InvalidChannelGroup(Exception):
    """A group name or member list is not acceptable."""
