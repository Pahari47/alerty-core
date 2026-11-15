"""Failures from a channel send. The message never includes a destination secret."""


class DeliveryError(Exception):
    """A send did not succeed.

    ``retryable`` is true for timeouts, connection failures, HTTP 429, and
    HTTP 5xx. Invalid config, unsupported channels, and other HTTP 4xx
    responses are permanent.
    """

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable
