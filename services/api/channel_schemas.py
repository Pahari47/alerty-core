"""HTTP bodies for /v1/channels. Responses include config so it can be edited."""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, StrictBool

from alertify.db.models.delivery import Channel
from alertify.db.models.enums import AlertMode

AlertModeValue = Literal["down_and_recovery", "down_only"]


class ChannelCreateRequest(BaseModel):
    name: str
    type: str
    config: dict[str, Any]
    enabled: StrictBool = True
    alert_mode: AlertModeValue = AlertMode.DOWN_AND_RECOVERY.value


class ChannelUpdateRequest(BaseModel):
    """A patch body. Only fields the client sent are applied.

    ``alert_mode`` defaults so an omitted field is valid. ``model_fields_set``
    is the list of fields that were present. Null is not a mode.
    """

    name: str | None = None
    type: str | None = None
    config: dict[str, Any] | None = None
    enabled: StrictBool | None = None
    alert_mode: AlertModeValue = AlertMode.DOWN_AND_RECOVERY.value


class ChannelResponse(BaseModel):
    id: uuid.UUID
    name: str
    type: str
    config: dict[str, Any]
    enabled: bool
    alert_mode: AlertModeValue
    created_at: datetime
    updated_at: datetime


def to_channel_response(channel: Channel) -> ChannelResponse:
    return ChannelResponse(
        id=channel.id,
        name=channel.name,
        type=channel.type,
        config=dict(channel.config),
        enabled=channel.enabled,
        alert_mode=_alert_mode(channel.alert_mode),
        created_at=channel.created_at,
        updated_at=channel.updated_at,
    )


def _alert_mode(value: str) -> AlertModeValue:
    if value == AlertMode.DOWN_AND_RECOVERY.value:
        return AlertMode.DOWN_AND_RECOVERY.value
    if value == AlertMode.DOWN_ONLY.value:
        return AlertMode.DOWN_ONLY.value
    raise ValueError("Channel alert mode must be down_and_recovery or down_only.")
