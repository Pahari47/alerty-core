"""Create, rename, and delete projects.

Flushes and does not commit. Deleting a project leaves its monitors in place.
The database sets their ``project_id`` to null.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.badges import ensure_project_badge
from alertify.db.models.monitoring import Project
from alertify.projects.errors import InvalidProject, ProjectNotFound

_NAME_MAX = 200


async def create_project(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    name: str,
) -> Project:
    """Insert a project and its badge. Duplicate names in one workspace are allowed."""
    project = Project(workspace_id=workspace_id, name=_require_name(name))
    session.add(project)
    await session.flush()
    await session.refresh(project)
    await ensure_project_badge(session, project)
    await session.refresh(project)
    return project


async def list_projects(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> list[Project]:
    """List this workspace's projects by name, then id."""
    statement = (
        select(Project)
        .where(Project.workspace_id == workspace_id)
        .order_by(Project.name.asc(), Project.id.asc())
    )
    return list(await session.scalars(statement))


async def rename_project(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    name: str,
) -> Project:
    """Rename the project in this workspace. A missing id raises ProjectNotFound."""
    project = await _get_project(session, workspace_id, project_id)
    project.name = _require_name(name)
    await session.flush()
    await session.refresh(project)
    return project


async def delete_project(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Delete the project and its badge. Monitors stay, ungrouped by the foreign key."""
    project = await _get_project(session, workspace_id, project_id)
    await session.delete(project)
    await session.flush()


async def _get_project(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> Project:
    project = await session.scalar(
        select(Project).where(
            Project.id == project_id,
            Project.workspace_id == workspace_id,
        )
    )
    if project is None:
        raise ProjectNotFound
    return project


def _require_name(name: object) -> str:
    if not isinstance(name, str):
        raise InvalidProject("Name must be a string.")
    trimmed = name.strip()
    if not trimmed or len(trimmed) > _NAME_MAX:
        raise InvalidProject("Name must be between 1 and 200 characters.")
    return trimmed
