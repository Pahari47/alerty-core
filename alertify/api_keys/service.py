"""Create, list, revoke, and authenticate workspace API keys.

Flushes and does not commit. The raw key is returned once from create and is
never stored. Callers that authenticate commit the ``last_used_at`` update.
"""

import hashlib
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.api_keys.errors import (
    ApiKeyAlreadyRevoked,
    ApiKeyNotFound,
    InvalidApiKey,
)
from alertify.auth.service import AuthContext, _context
from alertify.db.models.enums import ApiKeyAccess, MemberRole
from alertify.db.models.identity import ApiKey, User, Workspace, WorkspaceMember

_NAME_MAX = 200
# "afy_" plus 8 characters. ApiKey.key_prefix documents this display form.
_PREFIX_LENGTH = 12


@dataclass(frozen=True)
class CreatedApiKey:
    row: ApiKey
    raw_key: str = field(repr=False)


async def create_api_key(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    created_by_user_id: uuid.UUID,
    name: str,
    access: str = ApiKeyAccess.WRITE.value,
) -> CreatedApiKey:
    """Insert a key and return the row plus the raw secret.

    ``access`` is ``read`` or ``write``. The default is write.
    ``last_used_at`` and ``revoked_at`` stay null. The raw secret is not stored.
    """
    raw_key = "afy_" + secrets.token_urlsafe(32)
    row = ApiKey(
        workspace_id=workspace_id,
        created_by_user_id=created_by_user_id,
        name=_require_name(name),
        access=_require_access(access),
        key_prefix=raw_key[:_PREFIX_LENGTH],
        key_hash=_key_hash(raw_key),
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    return CreatedApiKey(row=row, raw_key=raw_key)


async def list_api_keys(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> list[ApiKey]:
    """List this workspace's keys, newest first, including revoked ones."""
    statement = (
        select(ApiKey)
        .where(ApiKey.workspace_id == workspace_id)
        .order_by(ApiKey.created_at.desc(), ApiKey.id.desc())
    )
    return list(await session.scalars(statement))


async def revoke_api_key(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    key_id: uuid.UUID,
    now: datetime,
) -> ApiKey:
    """Revoke the key in this workspace. A second revoke raises a conflict."""
    api_key = await session.scalar(
        select(ApiKey)
        .where(
            ApiKey.id == key_id,
            ApiKey.workspace_id == workspace_id,
        )
        .with_for_update()
    )
    if api_key is None:
        raise ApiKeyNotFound
    if api_key.revoked_at is not None:
        raise ApiKeyAlreadyRevoked
    api_key.revoked_at = now
    await session.flush()
    return api_key


async def authenticate_api_key(
    session: AsyncSession,
    raw_key: str,
    now: datetime,
) -> AuthContext | None:
    """Return the key's workspace context, or None.

    A missing key, a revoked key, and a missing plan all return None.
    On success, ``last_used_at`` is set and flushed. The caller commits
    that update.
    """
    if not isinstance(raw_key, str) or not raw_key:
        return None
    api_key = await session.scalar(
        select(ApiKey).where(ApiKey.key_hash == _key_hash(raw_key))
    )
    if api_key is None or api_key.revoked_at is not None:
        return None

    workspace = await session.get(Workspace, api_key.workspace_id)
    if workspace is None:
        return None
    acted = await _acting_member(
        session,
        api_key.workspace_id,
        api_key.created_by_user_id,
    )
    if acted is None:
        return None
    user, role = acted
    context = await _context(session, user, workspace, role, access=api_key.access)
    if context is None:
        return None
    api_key.last_used_at = now
    await session.flush()
    return context


async def _acting_member(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    created_by_user_id: uuid.UUID | None,
) -> tuple[User, str] | None:
    """Creator's membership, or the workspace's owner-then-oldest membership."""
    if created_by_user_id is not None:
        creator = await _member(session, workspace_id, created_by_user_id)
        if creator is not None:
            return creator
    return await _preferred_member(session, workspace_id)


async def _member(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> tuple[User, str] | None:
    row = (
        await session.execute(
            select(User, WorkspaceMember)
            .join(WorkspaceMember, WorkspaceMember.user_id == User.id)
            .where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == user_id,
            )
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    user, membership = row
    return user, membership.role


async def _preferred_member(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> tuple[User, str] | None:
    """Owner membership wins. Otherwise the oldest membership wins.

    Same preference as ``load_user_context``, scoped to this workspace.
    """
    owner_first = case(
        (WorkspaceMember.role == MemberRole.OWNER.value, 0),
        else_=1,
    )
    row = (
        await session.execute(
            select(User, WorkspaceMember)
            .join(WorkspaceMember, WorkspaceMember.user_id == User.id)
            .where(WorkspaceMember.workspace_id == workspace_id)
            .order_by(owner_first, WorkspaceMember.created_at, WorkspaceMember.id)
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    user, membership = row
    return user, membership.role


def _key_hash(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _require_access(access: object) -> str:
    if access in {ApiKeyAccess.READ.value, ApiKeyAccess.WRITE.value}:
        return str(access)
    raise InvalidApiKey("Access must be read or write.")


def _require_name(name: object) -> str:
    if not isinstance(name, str):
        raise InvalidApiKey("Name must be a string.")
    trimmed = name.strip()
    if not trimmed or len(trimmed) > _NAME_MAX:
        raise InvalidApiKey("Name must be between 1 and 200 characters.")
    return trimmed
