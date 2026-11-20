"""Discord connect failures a route can turn into an HTTP response.

Messages name the problem and never include a token, a header, or a URL.
"""


class DiscordNotConfigured(Exception):
    """The process has no bot token, or Discord did not return an application id."""

    def __init__(self) -> None:
        super().__init__("Discord is not configured")


class DiscordNotInServer(Exception):
    """Discord says the bot cannot see this guild."""

    def __init__(self) -> None:
        super().__init__("Alerty is not in that server.")


class DiscordUnavailable(Exception):
    """Discord failed in a way other than the bot leaving the server."""

    def __init__(self) -> None:
        super().__init__("Discord is unavailable.")


class DiscordInstallNotFound(Exception):
    """This workspace has no install for this guild."""

    def __init__(self) -> None:
        super().__init__("Discord server not found")
