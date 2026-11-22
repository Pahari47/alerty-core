"""HTTP bodies for /v1/projects."""

import uuid
from collections.abc import Sequence
from datetime import datetime

from pydantic import BaseModel

from alertify.db.models.monitoring import Project
from alertify.projects.service import ProjectMonitor
from services.api.badge_drawing import badge_url_for


class ProjectNameRequest(BaseModel):
    name: str


class ProjectMonitorResponse(BaseModel):
    id: uuid.UUID
    name: str
    status: str
    running: bool


class ProjectResponse(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    updated_at: datetime
    badge_token: str
    badge_url: str
    monitors: list[ProjectMonitorResponse]


def to_project_response(
    project: Project,
    badge_token: str,
    monitors: Sequence[ProjectMonitor],
) -> ProjectResponse:
    """The project page shows the name, badge, and its monitors.

    The ping key lives on the workspace. Monitor rows are id, name, status,
    and running. Ping tokens and URLs are not included.
    """
    return ProjectResponse(
        id=project.id,
        name=project.name,
        created_at=project.created_at,
        updated_at=project.updated_at,
        badge_token=badge_token,
        badge_url=badge_url_for(badge_token),
        monitors=[
            ProjectMonitorResponse(
                id=monitor.id,
                name=monitor.name,
                status=monitor.status,
                running=monitor.running,
            )
            for monitor in monitors
        ],
    )
