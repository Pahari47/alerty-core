"""Create, rename, and delete projects.

Flushes and does not commit. Deleting a project leaves its monitors in place.
Their slugs are cleared first, then the database sets ``project_id`` to null.
"""

import secrets
import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.badges import ensure_project_badge
from alertify.db.models.monitoring import Badge, Monitor, Project
from alertify.projects.errors import InvalidProject, ProjectNotFound

_NAME_MAX = 200
_PING_KEY_ATTEMPTS = 4  # first insert, then up to 3 new keys
_PING_KEY_CONSTRAINT = "uq_projects_ping_key"


async def create_project(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    name: str,
) -> Project:
    """Insert a project, its ping key, and its badge.

    Duplicate names in one workspace are allowed. The ping key is retried when
    it is already a ping token, a badge token, or another ping key. It is not
    logged.
    """
    project = Project(
        workspace_id=workspace_id,
        name=_require_name(name),
        ping_key=await _generate_ping_key(session),
    )
    await _insert_with_unique_key(session, project)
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
    """Delete the project and its badge.

    Monitors stay. Their slugs are cleared before the foreign key sets
    ``project_id`` to null, so a slug is not left on an ungrouped monitor.
    """
    project = await _get_project(session, workspace_id, project_id)
    monitors = list(
        await session.scalars(
            select(Monitor).where(
                Monitor.workspace_id == workspace_id,
                Monitor.project_id == project.id,
            )
        )
    )
    for monitor in monitors:
        monitor.slug = None
    await session.flush()
    await session.delete(project)
    await session.flush()


async def ping_keys_for_projects(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    project_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, str]:
    """Return ping keys for these projects in this workspace.

    The key is a secret. This function does not log it. An id outside the
    workspace is omitted.
    """
    ids = list(dict.fromkeys(project_ids))
    if not ids:
        return {}
    projects = await session.scalars(
        select(Project).where(
            Project.workspace_id == workspace_id,
            Project.id.in_(ids),
        )
    )
    return {project.id: project.ping_key for project in projects}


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


async def _generate_ping_key(session: AsyncSession) -> str:
    """Return a new secret that is not a ping token, badge token, or ping key."""
    for _ in range(_PING_KEY_ATTEMPTS):
        candidate = secrets.token_urlsafe(32)
        if len(candidate) < 32 or candidate != candidate.strip():
            continue
        if await _secret_taken(session, candidate):
            continue
        return candidate
    raise RuntimeError("Could not generate a project ping key")


async def _secret_taken(session: AsyncSession, candidate: str) -> bool:
    if await session.scalar(select(Project.id).where(Project.ping_key == candidate)):
        return True
    if await session.scalar(select(Monitor.id).where(Monitor.ping_token == candidate)):
        return True
    if await session.scalar(select(Badge.id).where(Badge.token == candidate)):
        return True
    return False


async def _insert_with_unique_key(session: AsyncSession, project: Project) -> None:
    last_error: IntegrityError | None = None
    for attempt in range(_PING_KEY_ATTEMPTS):
        if attempt:
            project.ping_key = await _generate_ping_key(session)
        try:
            async with session.begin_nested():
                session.add(project)
                await session.flush()
            return
        except IntegrityError as exc:
            if project in session:
                session.expunge(project)
            last_error = exc
            if _constraint_name(exc) != _PING_KEY_CONSTRAINT or attempt == _PING_KEY_ATTEMPTS - 1:
                raise
    if last_error is not None:
        raise last_error


def _constraint_name(exc: IntegrityError) -> str | None:
    orig = getattr(exc, "orig", None)
    seen: set[int] = set()
    while orig is not None and id(orig) not in seen:
        seen.add(id(orig))
        name = getattr(orig, "constraint_name", None)
        if name:
            return str(name)
        orig = getattr(orig, "orig", None) or getattr(orig, "__cause__", None)
    text = str(exc.orig) if exc.orig is not None else str(exc)
    if _PING_KEY_CONSTRAINT in text:
        return _PING_KEY_CONSTRAINT
    return None


def _require_name(name: object) -> str:
    if not isinstance(name, str):
        raise InvalidProject("Name must be a string.")
    trimmed = name.strip()
    if not trimmed or len(trimmed) > _NAME_MAX:
        raise InvalidProject("Name must be between 1 and 200 characters.")
    return trimmed
