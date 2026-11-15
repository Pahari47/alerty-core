"""Workspace API keys. The raw secret is returned only when a key is created."""

from alertify.api_keys.errors import (
    ApiKeyAlreadyRevoked,
    ApiKeyNotFound,
    InvalidApiKey,
)
from alertify.api_keys.service import (
    CreatedApiKey,
    authenticate_api_key,
    create_api_key,
    list_api_keys,
    revoke_api_key,
)

__all__ = [
    "ApiKeyAlreadyRevoked",
    "ApiKeyNotFound",
    "CreatedApiKey",
    "InvalidApiKey",
    "authenticate_api_key",
    "create_api_key",
    "list_api_keys",
    "revoke_api_key",
]
