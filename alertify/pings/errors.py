"""Ping failures a route can turn into an HTTP response."""


class PingNotFound(Exception):
    """No monitor has this ping token. The message never includes the token."""

    def __init__(self) -> None:
        super().__init__("Ping token not found")


class InvalidRid(Exception):
    """The rid query value is not one canonical UUID. The message is public."""

    def __init__(self) -> None:
        super().__init__("Invalid rid")


class OnlyPost(Exception):
    """A non-POST ping arrived for a monitor that records POST only.

    The message never includes the token. Raising this inserts no ping and
    changes no status, deadline, incident, or event.
    """

    def __init__(self) -> None:
        super().__init__("Only POST")


class PingKeyNotFound(Exception):
    """No project has this ping key. The message never includes the key."""

    def __init__(self) -> None:
        super().__init__("Ping key not found")


class SlugNotFound(Exception):
    """This ping key has no monitor with this slug. The message names neither."""

    def __init__(self) -> None:
        super().__init__("Slug not found")


class AmbiguousSlug(Exception):
    """Two or more monitors in the project share this slug. Nothing is recorded."""

    def __init__(self) -> None:
        super().__init__("Ambiguous slug")


class InvalidExitCode(Exception):
    """The exit-code path segment is not an integer from 0 through 255.

    The message is public. Raising this must not read a monitor or insert a ping.
    """

    def __init__(self) -> None:
        super().__init__("Invalid exit code")
