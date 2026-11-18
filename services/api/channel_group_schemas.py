"""HTTP bodies for /v1/channel-groups. Config is not part of a group."""

import uuid
from datetime import datetime

from pydantic import BaseModel, field_validator, model_validator

from alertify.db.models.monitoring import ChannelGroup

_NAME_MAX = 200


def _clean_name(value: str) -> str:
    """Strip a group name. Blank or longer than 200 characters is invalid."""
    trimmed = value.strip()
    if not trimmed or len(trimmed) > _NAME_MAX:
        raise ValueError("Name must be between 1 and 200 characters.")
    return trimmed


class ChannelGroupCreateRequest(BaseModel):
    name: str
    channel_ids: list[uuid.UUID]

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _clean_name(value)


class ChannelGroupUpdateRequest(BaseModel):
    name: str | None = None
    channel_ids: list[uuid.UUID] | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_nulls(cls, data: object) -> object:
        """Explicit null is malformed. An omitted field stays."""
        if isinstance(data, dict) and "name" in data and data["name"] is None:
            raise ValueError("Name must be a string.")
        if isinstance(data, dict) and "channel_ids" in data and data["channel_ids"] is None:
            raise ValueError("Channel ids must be a list.")
        return data

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _clean_name(value)


class ChannelGroupResponse(BaseModel):
    id: uuid.UUID
    name: str
    channel_ids: list[uuid.UUID]
    created_at: datetime
    updated_at: datetime


def to_channel_group_response(
    group: ChannelGroup,
    channel_ids: list[uuid.UUID],
) -> ChannelGroupResponse:
    return ChannelGroupResponse(
        id=group.id,
        name=group.name,
        channel_ids=list(channel_ids),
        created_at=group.created_at,
        updated_at=group.updated_at,
    )
