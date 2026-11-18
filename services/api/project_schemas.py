"""HTTP bodies for /v1/projects."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer
from pydantic.json_schema import SkipJsonSchema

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
    reveal_secrets: SkipJsonSchema[bool] = Field(default=True, exclude=True)

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A read-only caller cannot rebuild the slug URL. Other fields stay."""
        data = handler(self)
        if not self.reveal_secrets:
            data.pop("ping_key", None)
        return data


def to_project_response(
    project: Project,
    badge_token: str,
    *,
    reveal_secrets: bool,
) -> ProjectResponse:
    """Include the ping key so the project page can show it. Do not log it.

    A read-only caller leaves ``ping_key`` out of the JSON.
    """
    return ProjectResponse(
        id=project.id,
        name=project.name,
        ping_key=project.ping_key,
        created_at=project.created_at,
        updated_at=project.updated_at,
        badge_token=badge_token,
        badge_url=badge_url_for(badge_token),
        reveal_secrets=reveal_secrets,
    )
