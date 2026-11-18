"""Thin monitor routes. Rules live in alertify.monitors."""

from datetime import datetime, timezone
from typing import NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import AuthContext
from alertify.badges import links_for_monitors
from alertify.db.models.monitoring import Monitor
from alertify.incidents import list_incidents
from alertify.monitors import (
    InvalidMonitor,
    MonitorConflict,
    MonitorNotFound,
    ProjectNotFound,
    ScheduleError,
    channel_ids_by_monitor,
    clone_monitor,
    create_monitor,
    delete_monitor,
    get_monitor,
    group_ids_by_monitor,
    list_monitor_channel_ids,
    list_monitor_group_ids,
    list_monitors,
    pause_monitor,
    replace_monitor_channels,
    replace_monitor_groups,
    resume_monitor,
    running_by_monitor,
    update_monitor,
)
from alertify.pings import list_pings
from alertify.plans import PlanLimit
from alertify.projects import ping_keys_for_projects
from services.api.deps import get_session, get_workspace_context, require_write
from services.api.monitor_schemas import (
    IncidentsResponse,
    MonitorChannelsRequest,
    MonitorCreateRequest,
    MonitorGroupsRequest,
    MonitorResponse,
    MonitorUpdateRequest,
    PingResponse,
    to_incidents_response,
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
    context: AuthContext = Depends(require_write),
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
            only_post=body.only_post,
            description=body.description,
            slug=body.slug,
            keyword_filtering=body.keyword_filtering,
            failure_keywords=body.failure_keywords,
            success_keywords=body.success_keywords,
            start_keywords=body.start_keywords,
            keyword_no_match=body.keyword_no_match,
        )
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    response = await _monitor_response(
        session,
        context.workspace.id,
        monitor,
        now,
        reveal_secrets=True,
    )
    await session.commit()
    return response


@router.get("", response_model=list[MonitorResponse])
async def list_monitors_route(
    project_id: UUID | None = None,
    tag: str | None = None,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> list[MonitorResponse]:
    now = datetime.now(timezone.utc)
    try:
        monitors = await list_monitors(
            session,
            context.workspace.id,
            project_id=project_id,
            tag=tag,
        )
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    channel_ids = await channel_ids_by_monitor(session, monitors)
    group_ids = await group_ids_by_monitor(session, monitors)
    links = await links_for_monitors(session, monitors)
    running = await running_by_monitor(session, context.workspace.id, monitors, now)
    keys = await _ping_keys(session, context.workspace.id, monitors)
    return [
        to_monitor_response(
            monitor,
            channel_ids[monitor.id],
            group_ids[monitor.id],
            links[monitor.id],
            running[monitor.id],
            keys.get(monitor.project_id) if monitor.project_id is not None else None,
            reveal_secrets=context.is_write,
        )
        for monitor in monitors
    ]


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


@router.get("/{monitor_id}/incidents", response_model=IncidentsResponse)
async def list_incidents_route(
    monitor_id: UUID,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> IncidentsResponse:
    now = datetime.now(timezone.utc)
    try:
        history = await list_incidents(session, context.workspace.id, monitor_id, now)
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    return to_incidents_response(history)


@router.get("/{monitor_id}", response_model=MonitorResponse)
async def get_monitor_route(
    monitor_id: UUID,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    now = datetime.now(timezone.utc)
    try:
        monitor = await get_monitor(session, context.workspace.id, monitor_id)
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    return await _monitor_response(
        session,
        context.workspace.id,
        monitor,
        now,
        reveal_secrets=context.is_write,
    )


@router.patch("/{monitor_id}", response_model=MonitorResponse)
async def update_monitor_route(
    monitor_id: UUID,
    body: MonitorUpdateRequest,
    context: AuthContext = Depends(require_write),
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
    response = await _monitor_response(
        session,
        context.workspace.id,
        monitor,
        now,
        reveal_secrets=True,
    )
    await session.commit()
    return response


@router.delete("/{monitor_id}", status_code=204)
async def delete_monitor_route(
    monitor_id: UUID,
    context: AuthContext = Depends(require_write),
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        await delete_monitor(session, context.workspace.id, monitor_id)
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return Response(status_code=204)


@router.post("/{monitor_id}/clone", status_code=201, response_model=MonitorResponse)
async def clone_monitor_route(
    monitor_id: UUID,
    context: AuthContext = Depends(require_write),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    now = datetime.now(timezone.utc)
    try:
        monitor = await clone_monitor(
            session,
            context.workspace.id,
            monitor_id,
            now=now,
        )
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    response = await _monitor_response(
        session,
        context.workspace.id,
        monitor,
        now,
        reveal_secrets=True,
    )
    await session.commit()
    return response


@router.post("/{monitor_id}/pause", response_model=MonitorResponse)
async def pause_monitor_route(
    monitor_id: UUID,
    context: AuthContext = Depends(require_write),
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
    response = await _monitor_response(
        session,
        context.workspace.id,
        monitor,
        now,
        reveal_secrets=True,
    )
    await session.commit()
    return response


@router.post("/{monitor_id}/resume", response_model=MonitorResponse)
async def resume_monitor_route(
    monitor_id: UUID,
    context: AuthContext = Depends(require_write),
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
    response = await _monitor_response(
        session,
        context.workspace.id,
        monitor,
        now,
        reveal_secrets=True,
    )
    await session.commit()
    return response


@router.put("/{monitor_id}/channels", response_model=MonitorResponse)
async def replace_monitor_channels_route(
    monitor_id: UUID,
    body: MonitorChannelsRequest,
    context: AuthContext = Depends(require_write),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    try:
        monitor = await replace_monitor_channels(
            session,
            context.workspace.id,
            monitor_id,
            body.channel_ids,
        )
        now = datetime.now(timezone.utc)
        response = await _monitor_response(
            session,
            context.workspace.id,
            monitor,
            now,
            reveal_secrets=True,
        )
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return response


@router.put("/{monitor_id}/groups", response_model=MonitorResponse)
async def replace_monitor_groups_route(
    monitor_id: UUID,
    body: MonitorGroupsRequest,
    context: AuthContext = Depends(require_write),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    try:
        monitor = await replace_monitor_groups(
            session,
            context.workspace.id,
            monitor_id,
            body.group_ids,
        )
        now = datetime.now(timezone.utc)
        response = await _monitor_response(
            session,
            context.workspace.id,
            monitor,
            now,
            reveal_secrets=True,
        )
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return response


async def _monitor_response(
    session: AsyncSession,
    workspace_id: UUID,
    monitor: Monitor,
    now: datetime,
    *,
    reveal_secrets: bool,
) -> MonitorResponse:
    channel_ids = await list_monitor_channel_ids(session, workspace_id, monitor.id)
    group_ids = await list_monitor_group_ids(session, workspace_id, monitor.id)
    links = await links_for_monitors(session, [monitor])
    running = await running_by_monitor(session, workspace_id, [monitor], now)
    keys = await _ping_keys(session, workspace_id, [monitor])
    ping_key = keys.get(monitor.project_id) if monitor.project_id is not None else None
    return to_monitor_response(
        monitor,
        channel_ids,
        group_ids,
        links[monitor.id],
        running[monitor.id],
        ping_key,
        reveal_secrets=reveal_secrets,
    )


async def _ping_keys(
    session: AsyncSession,
    workspace_id: UUID,
    monitors: list[Monitor],
) -> dict[UUID, str]:
    """Ping keys for monitors that have a slug. The key is not logged."""
    project_ids = [
        monitor.project_id
        for monitor in monitors
        if monitor.slug is not None and monitor.project_id is not None
    ]
    return await ping_keys_for_projects(session, workspace_id, project_ids)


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
    if "only_post" in fields:
        updates["only_post"] = body.only_post
    if "description" in fields:
        updates["description"] = body.description
    if "slug" in fields:
        updates["slug"] = body.slug
    if "keyword_filtering" in fields:
        updates["keyword_filtering"] = body.keyword_filtering
    if "failure_keywords" in fields:
        updates["failure_keywords"] = body.failure_keywords
    if "success_keywords" in fields:
        updates["success_keywords"] = body.success_keywords
    if "start_keywords" in fields:
        updates["start_keywords"] = body.start_keywords
    if "keyword_no_match" in fields:
        updates["keyword_no_match"] = body.keyword_no_match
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
