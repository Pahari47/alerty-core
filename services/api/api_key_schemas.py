"""HTTP bodies for /v1/api-keys. The raw key is only on the create response."""

import uuid
from datetime import datetime

from pydantic import BaseModel

from alertify.db.models.identity import ApiKey


class ApiKeyNameRequest(BaseModel):
    name: str


class ApiKeyResponse(BaseModel):
    id: uuid.UUID
    name: str
    prefix: str
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


class ApiKeyCreatedResponse(BaseModel):
    id: uuid.UUID
    name: str
    prefix: str
    key: str
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


def to_api_key_response(row: ApiKey) -> ApiKeyResponse:
    return ApiKeyResponse(
        id=row.id,
        name=row.name,
        prefix=row.key_prefix,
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
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        revoked_at=row.revoked_at,
    )
