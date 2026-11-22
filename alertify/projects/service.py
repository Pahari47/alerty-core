"""Create, rename, and delete projects.

Flushes and does not commit. A project that still has monitors is not
deleted. An empty project is deleted, and its badge goes with it.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.badges import ensure_project_badge
from alertify.db.models.monitoring import Monitor, Project
from alertify.monitors.running import running_by_monitor
from alertify.projects.errors import InvalidProject, ProjectNotEmpty, ProjectNotFound

_NAME_MAX = 200


@dataclass(frozen=True)
class ProjectMonitor:
    """A monitor row on a project response. Ping secrets are not included."""

    id: uuid.UUID
    name: str
    status: str
    running: bool


async def create_project(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    name: str,
) -> Project:
    """Insert a project and its badge. Duplicate names in one workspace are allowed.

    A project does not get a ping key. The account has one key, on the workspace.
    """
    project = Project(
        workspace_id=workspace_id,
        name=_require_name(name),
    )
    session.add(project)
    await session.flush()
    await session.refresh(project)
    await ensure_project_badge(session, project)
    await session.refresh(project)
    return project


async def project_names(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    project_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, str]:
    """Current names for these projects in this workspace.

    An id that is missing, or that belongs to another workspace, is absent.
    """
    unique = list(dict.fromkeys(project_ids))
    if not unique:
        return {}
    rows = await session.execute(
        select(Project.id, Project.name).where(
            Project.workspace_id == workspace_id,
            Project.id.in_(unique),
        )
    )
    return {project_id: name for project_id, name in rows.all()}


async def monitors_for_projects(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    projects: Sequence[Project],
    now: datetime,
) -> dict[uuid.UUID, list[ProjectMonitor]]:
    """Monitors in each project, ordered by name, then id.

    ``running`` is the same flag ``running_by_monitor`` reports for the
    monitor list. A project in another workspace maps to an empty list.
    The read does not include ping tokens or URLs.
    """
    result: dict[uuid.UUID, list[ProjectMonitor]] = {project.id: [] for project in projects}
    owned_ids = [project.id for project in projects if project.workspace_id == workspace_id]
    if not owned_ids:
        return result

    monitors = list(
        await session.scalars(
            select(Monitor)
            .where(
                Monitor.workspace_id == workspace_id,
                Monitor.project_id.in_(owned_ids),
            )
            .order_by(Monitor.name.asc(), Monitor.id.asc())
        )
    )
    running = await running_by_monitor(session, workspace_id, monitors, now)
    for monitor in monitors:
        if monitor.project_id not in result:
            continue
        result[monitor.project_id].append(
            ProjectMonitor(
                id=monitor.id,
                name=monitor.name,
                status=monitor.status,
                running=running[monitor.id],
            )
        )
    return result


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
    """Delete an empty project and its badge.

    A project that still has a monitor raises ``ProjectNotEmpty``. Those
    monitors stay in the project, and their slugs stay set.
    """
    project = await _get_project(session, workspace_id, project_id)
    monitor_id = await session.scalar(
        select(Monitor.id)
        .where(
            Monitor.workspace_id == workspace_id,
            Monitor.project_id == project.id,
        )
        .limit(1)
    )
    if monitor_id is not None:
        raise ProjectNotEmpty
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
