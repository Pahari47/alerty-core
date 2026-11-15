"""HTTP bodies for /v1/projects."""

import uuid
from datetime import datetime

from pydantic import BaseModel

from alertify.db.models.monitoring import Project


class ProjectNameRequest(BaseModel):
    name: str


class ProjectResponse(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    updated_at: datetime


def to_project_response(project: Project) -> ProjectResponse:
    return ProjectResponse(
        id=project.id,
        name=project.name,
        created_at=project.created_at,
        updated_at=project.updated_at,
    )
