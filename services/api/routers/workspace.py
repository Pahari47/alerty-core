"""Thin workspace routes. Rules live in alertify.workspaces."""

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import AuthContext
from alertify.db.models.enums import MemberRole
from alertify.workspaces import update_report
from services.api.deps import get_session, get_workspace_context
from services.api.workspace_schemas import WorkspaceReportRequest, WorkspaceSettingsResponse

router = APIRouter(prefix="/v1/workspace", tags=["workspace"])


@router.get("", response_model=WorkspaceSettingsResponse)
async def get_workspace(
    context: AuthContext = Depends(get_workspace_context),
) -> WorkspaceSettingsResponse:
    workspace = context.workspace
    return _response(workspace.id, workspace.name, workspace.report)


@router.patch("", response_model=WorkspaceSettingsResponse)
async def patch_workspace(
    body: WorkspaceReportRequest,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> WorkspaceSettingsResponse:
    if context.role != MemberRole.OWNER.value:
        raise HTTPException(
            status_code=403,
            detail="Only an owner can change the workspace report.",
        )
    workspace = await update_report(
        session,
        context.workspace.id,
        body.report,
        datetime.now(timezone.utc),
    )
    await session.commit()
    return _response(workspace.id, workspace.name, workspace.report)


def _response(
    workspace_id: uuid.UUID,
    name: str,
    report: str,
) -> WorkspaceSettingsResponse:
    return WorkspaceSettingsResponse(id=workspace_id, name=name, report=report)
