"""HTTP bodies for /v1/workspace. The auth response does not use these."""

import uuid
from typing import Literal

from pydantic import BaseModel, model_validator

ReportValue = Literal["off", "weekly", "monthly"]
ReminderValue = Literal["off", "hourly", "daily"]


class WorkspaceSettingsRequest(BaseModel):
    """A patch body. Only fields the client sent are applied.

    Defaults make each field optional. ``model_fields_set`` is the list of
    fields that were present. Null is not a cadence, so it fails validation.
    """

    report: ReportValue = "off"
    reminder: ReminderValue = "off"

    @model_validator(mode="after")
    def require_a_field(self) -> "WorkspaceSettingsRequest":
        if not self.model_fields_set:
            raise ValueError("report or reminder is required")
        return self


class WorkspaceSettingsResponse(BaseModel):
    id: uuid.UUID
    name: str
    report: ReportValue
    reminder: ReminderValue
