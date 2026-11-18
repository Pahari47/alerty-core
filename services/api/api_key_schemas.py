"""HTTP bodies for /v1/api-keys. The raw key is only on the create response."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from alertify.db.models.enums import ApiKeyAccess
from alertify.db.models.identity import ApiKey

ApiKeyAccessValue = Literal["read", "write"]


class ApiKeyNameRequest(BaseModel):
    name: str
    access: ApiKeyAccessValue = ApiKeyAccess.WRITE.value


class ApiKeyResponse(BaseModel):
    id: uuid.UUID
    name: str
    prefix: str
    access: ApiKeyAccessValue
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


class ApiKeyCreatedResponse(BaseModel):
    id: uuid.UUID
    name: str
    prefix: str
    key: str
    access: ApiKeyAccessValue
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


def to_api_key_response(row: ApiKey) -> ApiKeyResponse:
    return ApiKeyResponse(
        id=row.id,
        name=row.name,
        prefix=row.key_prefix,
        access=_access(row.access),
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        revoked_at=row.revoked_at,
    )


def to_created_api_key_response(row: ApiKey, raw_key: str) -> ApiKeyCreatedResponse:
    return ApiKeyCreatedResponse(
        id=row.id,
        name=row.name,
        prefix=row.key_prefix,
        key=raw_key,
        access=_access(row.access),
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        revoked_at=row.revoked_at,
    )


def _access(value: str) -> ApiKeyAccessValue:
    if value == ApiKeyAccess.READ.value:
        return ApiKeyAccess.READ.value
    if value == ApiKeyAccess.WRITE.value:
        return ApiKeyAccess.WRITE.value
    raise ValueError("API key access must be read or write.")
