"""Slack connect failures a route can turn into an HTTP response.

Messages name the problem and never include a client secret, a signing
secret, an OAuth code, an access token, or a webhook URL.
"""


class SlackNotConfigured(Exception):
    """The process has no Slack client id or client secret."""

    def __init__(self) -> None:
        super().__init__("Slack is not configured")


class SlackConnectFailed(Exception):
    """The callback did not produce an install. The message has no secret."""

    def __init__(self) -> None:
        super().__init__("Slack connect failed")
