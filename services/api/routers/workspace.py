"""Thin workspace routes. Rules live in alertify.workspaces."""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import AuthContext
from alertify.db.models.enums import MemberRole
from alertify.db.models.identity import Workspace
from alertify.workspaces import (
    PingKeyExists,
    PingKeyNotFound,
    generate_workspace_ping_key,
    regenerate_workspace_ping_key,
    update_reminder,
    update_report,
)
from services.api.deps import get_session
from services.api.limits import limit_ping_key, limit_read, limit_write
from services.api.workspace_schemas import WorkspaceSettingsRequest, WorkspaceSettingsResponse

router = APIRouter(prefix="/v1/workspace", tags=["workspace"])

_OWNER_DETAIL = "Only an owner can change the workspace."


@router.get("", response_model=WorkspaceSettingsResponse)
async def get_workspace(
    context: AuthContext = Depends(limit_read),
) -> WorkspaceSettingsResponse:
    return _response(context.workspace, reveal_secrets=context.is_write)


@router.patch("", response_model=WorkspaceSettingsResponse)
async def patch_workspace(
    body: WorkspaceSettingsRequest,
    context: AuthContext = Depends(limit_write),
    session: AsyncSession = Depends(get_session),
) -> WorkspaceSettingsResponse:
    if context.role != MemberRole.OWNER.value:
        raise HTTPException(status_code=403, detail=_OWNER_DETAIL)
    fields = body.model_fields_set
    now = datetime.now(timezone.utc)
    workspace_id = context.workspace.id
    workspace = context.workspace
    if "report" in fields:
        workspace = await update_report(session, workspace_id, body.report, now)
    if "reminder" in fields:
        workspace = await update_reminder(session, workspace_id, body.reminder, now)
    await session.commit()
    return _response(workspace, reveal_secrets=True)


@router.post("/ping-key", status_code=201, response_model=WorkspaceSettingsResponse)
async def create_ping_key(
    context: AuthContext = Depends(limit_ping_key),
    session: AsyncSession = Depends(get_session),
) -> WorkspaceSettingsResponse:
    if context.role != MemberRole.OWNER.value:
        raise HTTPException(status_code=403, detail=_OWNER_DETAIL)
    try:
        workspace = await generate_workspace_ping_key(session, context.workspace.id)
    except PingKeyExists as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    response = _response(workspace, reveal_secrets=True)
    await session.commit()
    return response


@router.post("/ping-key/regenerate", response_model=WorkspaceSettingsResponse)
async def regenerate_ping_key(
    context: AuthContext = Depends(limit_ping_key),
    session: AsyncSession = Depends(get_session),
) -> WorkspaceSettingsResponse:
    if context.role != MemberRole.OWNER.value:
        raise HTTPException(status_code=403, detail=_OWNER_DETAIL)
    try:
        workspace = await regenerate_workspace_ping_key(session, context.workspace.id)
    except PingKeyNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response = _response(workspace, reveal_secrets=True)
    await session.commit()
    return response


def _response(workspace: Workspace, *, reveal_secrets: bool) -> WorkspaceSettingsResponse:
    return WorkspaceSettingsResponse(
        id=workspace.id,
        name=workspace.name,
        report=workspace.report,
        reminder=workspace.reminder,
        ping_key=workspace.ping_key,
        reveal_secrets=reveal_secrets,
    )
