"""API key failures a route can turn into an HTTP response."""


class ApiKeyNotFound(Exception):
    """No API key with this id exists in the caller's workspace."""

    def __init__(self) -> None:
        super().__init__("API key not found")


class ApiKeyAlreadyRevoked(Exception):
    """This API key was already revoked."""

    def __init__(self) -> None:
        super().__init__("API key is already revoked.")


class InvalidApiKey(Exception):
    """An API key name is not acceptable."""
