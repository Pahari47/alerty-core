"""Thin monitor routes. Rules live in alertify.monitors."""

from datetime import datetime, timezone
from typing import NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import AuthContext
from alertify.incidents import list_incidents
from alertify.monitors import (
    InvalidMonitor,
    MonitorConflict,
    MonitorNotFound,
    ProjectNotFound,
    ScheduleError,
    create_monitor,
    delete_monitor,
    get_monitor,
    list_monitors,
    pause_monitor,
    resume_monitor,
    update_monitor,
)
from alertify.pings import list_pings
from alertify.plans import PlanLimit
from services.api.deps import get_session, get_workspace_context
from services.api.monitor_schemas import (
    IncidentResponse,
    MonitorCreateRequest,
    MonitorResponse,
    MonitorUpdateRequest,
    PingResponse,
    to_incident_response,
    to_monitor_response,
    to_ping_response,
)

router = APIRouter(prefix="/v1/monitors", tags=["monitors"])

_DOMAIN_ERRORS = (
    ScheduleError,
    InvalidMonitor,
    ProjectNotFound,
    MonitorNotFound,
    MonitorConflict,
    PlanLimit,
)


@router.post("", status_code=201, response_model=MonitorResponse)
async def create_monitor_route(
    body: MonitorCreateRequest,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    now = datetime.now(timezone.utc)
    try:
        monitor = await create_monitor(
            session,
            context.workspace.id,
            name=body.name,
            grace_period_seconds=body.grace_period_seconds,
            project_id=body.project_id,
            tags=body.tags,
            schedule=body.schedule,
            now=now,
        )
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return to_monitor_response(monitor)


@router.get("", response_model=list[MonitorResponse])
async def list_monitors_route(
    project_id: UUID | None = None,
    tag: str | None = None,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> list[MonitorResponse]:
    try:
        monitors = await list_monitors(
            session,
            context.workspace.id,
            project_id=project_id,
            tag=tag,
        )
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    return [to_monitor_response(monitor) for monitor in monitors]


@router.get("/{monitor_id}/pings", response_model=list[PingResponse])
async def list_pings_route(
    monitor_id: UUID,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> list[PingResponse]:
    now = datetime.now(timezone.utc)
    try:
        pings = await list_pings(session, context.workspace.id, monitor_id, now)
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    return [to_ping_response(ping) for ping in pings]


@router.get("/{monitor_id}/incidents", response_model=list[IncidentResponse])
async def list_incidents_route(
    monitor_id: UUID,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> list[IncidentResponse]:
    try:
        incidents = await list_incidents(session, context.workspace.id, monitor_id)
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    return [to_incident_response(incident) for incident in incidents]


@router.get("/{monitor_id}", response_model=MonitorResponse)
async def get_monitor_route(
    monitor_id: UUID,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    try:
        monitor = await get_monitor(session, context.workspace.id, monitor_id)
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    return to_monitor_response(monitor)


@router.patch("/{monitor_id}", response_model=MonitorResponse)
async def update_monitor_route(
    monitor_id: UUID,
    body: MonitorUpdateRequest,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    now = datetime.now(timezone.utc)
    try:
        monitor = await update_monitor(
            session,
            context.workspace.id,
            monitor_id,
            now=now,
            **_updates(body),
        )
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return to_monitor_response(monitor)


@router.delete("/{monitor_id}", status_code=204)
async def delete_monitor_route(
    monitor_id: UUID,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        await delete_monitor(session, context.workspace.id, monitor_id)
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return Response(status_code=204)


@router.post("/{monitor_id}/pause", response_model=MonitorResponse)
async def pause_monitor_route(
    monitor_id: UUID,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    now = datetime.now(timezone.utc)
    try:
        monitor = await pause_monitor(
            session,
            context.workspace.id,
            monitor_id,
            now=now,
        )
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return to_monitor_response(monitor)


@router.post("/{monitor_id}/resume", response_model=MonitorResponse)
async def resume_monitor_route(
    monitor_id: UUID,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    now = datetime.now(timezone.utc)
    try:
        monitor = await resume_monitor(
            session,
            context.workspace.id,
            monitor_id,
            now=now,
        )
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return to_monitor_response(monitor)


def _updates(body: MonitorUpdateRequest) -> dict[str, object]:
    """Pass only fields the client sent, including explicit null."""
    fields = body.model_fields_set
    updates: dict[str, object] = {}
    if "name" in fields:
        updates["name"] = body.name
    if "grace_period_seconds" in fields:
        updates["grace_period_seconds"] = body.grace_period_seconds
    if "project_id" in fields:
        updates["project_id"] = body.project_id
    if "tags" in fields:
        updates["tags"] = body.tags
    if "schedule" in fields:
        updates["schedule"] = body.schedule
    return updates


def _raise_domain(exc: Exception) -> NoReturn:
    if isinstance(exc, (ScheduleError, InvalidMonitor, PlanLimit)):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, ProjectNotFound):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, MonitorNotFound):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, MonitorConflict):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    raise exc
