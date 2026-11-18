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
    ping_key: str
    created_at: datetime
    updated_at: datetime
    badge_token: str
    badge_url: str


def to_project_response(project: Project, badge_token: str) -> ProjectResponse:
    """Include the ping key so the project page can show it. Do not log it."""
    return ProjectResponse(
        id=project.id,
        name=project.name,
        ping_key=project.ping_key,
        created_at=project.created_at,
        updated_at=project.updated_at,
        badge_token=badge_token,
        badge_url=badge_url_for(badge_token),
    )
