"""Workspace rules."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.enums import MemberRole
from alertify.db.models.identity import User, Workspace, WorkspaceMember
from alertify.plans import default_plan_id
from alertify.workspaces.ping_key import (
    PingKeyExists,
    PingKeyNotFound,
    generate_workspace_ping_key,
    regenerate_workspace_ping_key,
)
from alertify.workspaces.settings import update_reminder, update_report

_WORKSPACE_SUFFIX = "'s workspace"
_WORKSPACE_NAME_MAX = 200
_DEFAULT_PROJECT_NAME = "Default"


def workspace_name_for(owner_name: str) -> str:
    """Return "{trimmed name}'s workspace", at most 200 characters."""
    trimmed = owner_name.strip()
    if not trimmed:
        raise ValueError("name must not be blank")
    combined = f"{trimmed}{_WORKSPACE_SUFFIX}"
    if len(combined) <= _WORKSPACE_NAME_MAX:
        return combined
    room = _WORKSPACE_NAME_MAX - len(_WORKSPACE_SUFFIX)
    prefix = trimmed[:room].rstrip()
    if not prefix:
        raise ValueError("name must not be blank")
    return f"{prefix}{_WORKSPACE_SUFFIX}"


async def create_owner_workspace(
    session: AsyncSession,
    user: User,
) -> tuple[Workspace, WorkspaceMember]:
    """Create a workspace on the default plan and an owner membership.

    Also creates the Default project and one enabled email channel aimed
    at the account address. Fails when no default plan exists, instead of
    inserting a workspace without a plan. An existing workspace is left
    alone. This function flushes and does not commit.
    """
    plan_id = await default_plan_id(session)
    workspace_id = uuid.uuid4()
    workspace = Workspace(
        id=workspace_id,
        name=workspace_name_for(user.name),
        plan_id=plan_id,
    )
    membership = WorkspaceMember(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        user_id=user.id,
        role=MemberRole.OWNER.value,
    )
    session.add(workspace)
    session.add(membership)
    await session.flush()
    # Imported here so projects can stay free of a workspaces import.
    from alertify.projects import create_project

    await create_project(session, workspace.id, _DEFAULT_PROJECT_NAME)
    # Imported here so channels can stay free of a workspaces import.
    from alertify.channels import create_channel
    from alertify.db.models.enums import AlertMode, ChannelType

    await create_channel(
        session,
        workspace.id,
        name="Email",
        type=ChannelType.EMAIL.value,
        config={"to": user.email},
        enabled=True,
        alert_mode=AlertMode.DOWN_AND_RECOVERY.value,
    )
    return workspace, membership


__all__ = [
    "PingKeyExists",
    "PingKeyNotFound",
    "create_owner_workspace",
    "generate_workspace_ping_key",
    "regenerate_workspace_ping_key",
    "update_reminder",
    "update_report",
    "workspace_name_for",
]
