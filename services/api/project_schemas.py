"""HTTP bodies for /v1/projects."""

import uuid
from datetime import datetime

from pydantic import BaseModel

from alertify.db.models.monitoring import Project
from services.api.badge_drawing import badge_url_for


class ProjectNameRequest(BaseModel):
    name: str


class ProjectResponse(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    updated_at: datetime
    badge_token: str
    badge_url: str


def to_project_response(project: Project, badge_token: str) -> ProjectResponse:
    """The project page shows the name and badge. The ping key lives on the workspace."""
    return ProjectResponse(
        id=project.id,
        name=project.name,
        created_at=project.created_at,
        updated_at=project.updated_at,
        badge_token=badge_token,
        badge_url=badge_url_for(badge_token),
    )
