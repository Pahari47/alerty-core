"""HTTP bodies for /v1/workspace. The auth response does not use these."""

import uuid
from typing import Literal

from pydantic import BaseModel

ReportValue = Literal["off", "weekly", "monthly"]


class WorkspaceReportRequest(BaseModel):
    report: ReportValue


class WorkspaceSettingsResponse(BaseModel):
    id: uuid.UUID
    name: str
    report: ReportValue
