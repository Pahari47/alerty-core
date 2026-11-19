"""One ping key per workspace. Flushes and does not commit. The key is not logged."""

import secrets
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.identity import Workspace
from alertify.db.models.monitoring import Badge, Monitor

_ATTEMPTS = 4
_UNIQUE = "uq_workspaces_ping_key"


class PingKeyExists(Exception):
    """This workspace already has a ping key."""

    def __init__(self) -> None:
        super().__init__("A ping key already exists")


class PingKeyNotFound(Exception):
    """This workspace has no ping key to replace."""

    def __init__(self) -> None:
        super().__init__("Ping key not found")


async def generate_workspace_ping_key(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> Workspace:
    """Set the workspace ping key when it is still null.

    The value is not a monitor ping token, a badge token, or another ping
    key. A key that is already set raises ``PingKeyExists`` and is left as
    it is. The key is not logged.
    """
    workspace = await _lock_workspace(session, workspace_id)
    if workspace.ping_key is not None:
        raise PingKeyExists
    await _assign_new_key(session, workspace)
    return workspace


async def regenerate_workspace_ping_key(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> Workspace:
    """Replace the workspace ping key. Monitor ping tokens stay as they are.

    A workspace with no key raises ``PingKeyNotFound``. The new value follows
    the same collision rules as the first key. The key is not logged.
    """
    workspace = await _lock_workspace(session, workspace_id)
    if workspace.ping_key is None:
        raise PingKeyNotFound
    await _assign_new_key(session, workspace)
    return workspace


async def _lock_workspace(session: AsyncSession, workspace_id: uuid.UUID) -> Workspace:
    workspace = await session.scalar(
        select(Workspace)
        .where(Workspace.id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if workspace is None:
        raise LookupError("workspace is missing")
    return workspace


async def _assign_new_key(session: AsyncSession, workspace: Workspace) -> None:
    last_error: IntegrityError | None = None
    for attempt in range(_ATTEMPTS):
        workspace.ping_key = await _fresh_key(session)
        try:
            async with session.begin_nested():
                await session.flush()
            return
        except IntegrityError as exc:
            last_error = exc
            if _constraint_name(exc) != _UNIQUE or attempt == _ATTEMPTS - 1:
                raise
    if last_error is not None:
        raise last_error


async def _fresh_key(session: AsyncSession) -> str:
    """Return a secret that is not already a ping token, badge token, or ping key."""
    for _ in range(_ATTEMPTS):
        candidate = secrets.token_urlsafe(32)
        if len(candidate) < 32 or candidate != candidate.strip():
            continue
        if await _secret_taken(session, candidate):
            continue
        return candidate
    raise RuntimeError("Could not generate a workspace ping key")


async def _secret_taken(session: AsyncSession, candidate: str) -> bool:
    if await session.scalar(select(Workspace.id).where(Workspace.ping_key == candidate)):
        return True
    if await session.scalar(select(Monitor.id).where(Monitor.ping_token == candidate)):
        return True
    if await session.scalar(select(Badge.id).where(Badge.token == candidate)):
        return True
    return False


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
    if _UNIQUE in text:
        return _UNIQUE
    return None
