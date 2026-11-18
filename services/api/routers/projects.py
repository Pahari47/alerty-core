"""Thin project routes. Rules live in alertify.projects."""

from typing import NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import AuthContext
from alertify.badges import tokens_for_projects
from alertify.db.models.monitoring import Project
from alertify.projects import (
    InvalidProject,
    ProjectNotFound,
    create_project,
    delete_project,
    list_projects,
    rename_project,
)
from services.api.deps import get_session, get_workspace_context, require_write
from services.api.project_schemas import (
    ProjectNameRequest,
    ProjectResponse,
    to_project_response,
)

router = APIRouter(prefix="/v1/projects", tags=["projects"])

_DOMAIN_ERRORS = (InvalidProject, ProjectNotFound)


@router.post("", status_code=201, response_model=ProjectResponse)
async def create_project_route(
    body: ProjectNameRequest,
    context: AuthContext = Depends(require_write),
    session: AsyncSession = Depends(get_session),
) -> ProjectResponse:
    try:
        project = await create_project(session, context.workspace.id, body.name)
        response = await _project_response(session, project, reveal_secrets=True)
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return response


@router.get("", response_model=list[ProjectResponse])
async def list_projects_route(
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> list[ProjectResponse]:
    projects = await list_projects(session, context.workspace.id)
    tokens = await tokens_for_projects(session, projects)
    return [
        to_project_response(
            project,
            tokens[project.id],
            reveal_secrets=context.is_write,
        )
        for project in projects
    ]


@router.patch("/{project_id}", response_model=ProjectResponse)
async def rename_project_route(
    project_id: UUID,
    body: ProjectNameRequest,
    context: AuthContext = Depends(require_write),
    session: AsyncSession = Depends(get_session),
) -> ProjectResponse:
    try:
        project = await rename_project(
            session,
            context.workspace.id,
            project_id,
            body.name,
        )
        response = await _project_response(session, project, reveal_secrets=True)
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return response


@router.delete("/{project_id}", status_code=204)
async def delete_project_route(
    project_id: UUID,
    context: AuthContext = Depends(require_write),
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        await delete_project(session, context.workspace.id, project_id)
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return Response(status_code=204)


async def _project_response(
    session: AsyncSession,
    project: Project,
    *,
    reveal_secrets: bool,
) -> ProjectResponse:
    tokens = await tokens_for_projects(session, [project])
    return to_project_response(
        project,
        tokens[project.id],
        reveal_secrets=reveal_secrets,
    )


def _raise_domain(exc: Exception) -> NoReturn:
    if isinstance(exc, InvalidProject):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, ProjectNotFound):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    raise exc
