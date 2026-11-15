"""HTTP bodies for /v1/channels. Responses include config so it can be edited."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, StrictBool

from alertify.db.models.delivery import Channel


class ChannelCreateRequest(BaseModel):
    name: str
    type: str
    config: dict[str, Any]
    enabled: StrictBool = True


class ChannelUpdateRequest(BaseModel):
    name: str | None = None
    type: str | None = None
    config: dict[str, Any] | None = None
    enabled: StrictBool | None = None


class ChannelResponse(BaseModel):
    id: uuid.UUID
    name: str
    type: str
    config: dict[str, Any]
    enabled: bool
    created_at: datetime
    updated_at: datetime


def to_channel_response(channel: Channel) -> ChannelResponse:
    return ChannelResponse(
        id=channel.id,
        name=channel.name,
        type=channel.type,
        config=dict(channel.config),
        enabled=channel.enabled,
        created_at=channel.created_at,
        updated_at=channel.updated_at,
    )
