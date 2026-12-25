"""Thin monitor routes. Rules live in alertify.monitors."""

from datetime import datetime, timezone
from typing import NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import AuthContext
from alertify.badges import links_for_monitors
from alertify.db.session import session_factory
from alertify.delivery_queue import publish_unprocessed_alerts
from alertify.due import remove_due, sync_due
from alertify.redis import redis_enabled
from alertify.db.models.enums import PingKind
from alertify.db.models.identity import Workspace
from alertify.db.models.monitoring import Monitor
from alertify.incidents import list_incidents
from alertify.monitors import (
    InvalidMonitor,
    MonitorConflict,
    MonitorNotFound,
    ProjectNotFound,
    ScheduleError,
    SlugConflict,
    alert_channels_by_monitor,
    channel_ids_by_monitor,
    clone_monitor,
    create_monitor,
    delete_monitor,
    get_monitor,
    get_monitor_by_reference,
    group_ids_by_monitor,
    list_monitors,
    pause_monitor,
    replace_monitor_channels,
    replace_monitor_groups,
    require_assigned_project,
    resume_monitor,
    running_by_monitor,
    update_monitor,
)
from alertify.pings import PingNotFound, list_pings, record_ping
from alertify.plans import PlanLimit
from alertify.projects import project_names
from services.api.deps import get_session
from services.api.limits import limit_read, limit_test, limit_write
from services.api.monitor_schemas import (
    IncidentsResponse,
    MonitorChannelsRequest,
    MonitorCloneRequest,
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

_TEST_PING_BODY = "Alerty test ping."

_DOMAIN_ERRORS = (
    ScheduleError,
    InvalidMonitor,
    ProjectNotFound,
    MonitorNotFound,
    MonitorConflict,
    SlugConflict,
    PlanLimit,
)


@router.post("", status_code=201, response_model=MonitorResponse)
async def create_monitor_route(
    body: MonitorCreateRequest,
    context: AuthContext = Depends(limit_write),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    now = datetime.now(timezone.utc)
    try:
        project_id = require_assigned_project(body.project_id)
        monitor = await create_monitor(
            session,
            context.workspace.id,
            name=body.name,
            grace_period_seconds=body.grace_period_seconds,
            project_id=project_id,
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
    await _sync_due(monitor)
    return response


@router.get("", response_model=list[MonitorResponse])
async def list_monitors_route(
    project_id: UUID | None = None,
    tag: str | None = None,
    context: AuthContext = Depends(limit_read),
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
    return await _monitor_responses(
        session,
        context.workspace.id,
        monitors,
        now,
        reveal_secrets=context.is_write,
        ping_key=context.workspace.ping_key,
    )


@router.get("/{monitor_id}/pings", response_model=list[PingResponse])
async def list_pings_route(
    monitor_id: UUID,
    context: AuthContext = Depends(limit_read),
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
    context: AuthContext = Depends(limit_read),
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
    monitor_id: str,
    context: AuthContext = Depends(limit_read),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    now = datetime.now(timezone.utc)
    try:
        monitor = await get_monitor_by_reference(session, context.workspace.id, monitor_id)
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
    context: AuthContext = Depends(limit_write),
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
    await _sync_due(monitor)
    return response


@router.delete("/{monitor_id}", status_code=204)
async def delete_monitor_route(
    monitor_id: UUID,
    context: AuthContext = Depends(limit_write),
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        await delete_monitor(session, context.workspace.id, monitor_id)
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    await remove_due(monitor_id)
    return Response(status_code=204)


@router.post("/{monitor_id}/clone", status_code=201, response_model=MonitorResponse)
async def clone_monitor_route(
    monitor_id: UUID,
    request: Request,
    context: AuthContext = Depends(limit_write),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    now = datetime.now(timezone.utc)
    slug = await _clone_slug(request)
    try:
        monitor = await clone_monitor(
            session,
            context.workspace.id,
            monitor_id,
            now=now,
            slug=slug,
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
    await _sync_due(monitor)
    return response


@router.post("/{monitor_id}/pause", response_model=MonitorResponse)
async def pause_monitor_route(
    monitor_id: UUID,
    context: AuthContext = Depends(limit_write),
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
    await _sync_due(monitor)
    return response


@router.post("/{monitor_id}/test", response_model=MonitorResponse)
async def test_ping_route(
    monitor_id: UUID,
    context: AuthContext = Depends(limit_test),
    session: AsyncSession = Depends(get_session),
) -> MonitorResponse:
    """Record one POST success check-in through the function ingest uses.

    There is no request body. Keyword classification is skipped for this
    call, so the ping stays a success. The token and the stored body are
    not logged.
    """
    now = datetime.now(timezone.utc)
    try:
        monitor = await get_monitor(session, context.workspace.id, monitor_id)
        monitor = await record_ping(
            session,
            monitor.ping_token,
            PingKind.SUCCESS,
            now,
            body=_TEST_PING_BODY,
            rid=None,
            exit_code=None,
            method="POST",
            classify=False,
        )
    except PingNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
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
    await _sync_due(monitor)
    await _publish_alerts(monitor.id)
    return response


@router.post("/{monitor_id}/resume", response_model=MonitorResponse)
async def resume_monitor_route(
    monitor_id: UUID,
    context: AuthContext = Depends(limit_write),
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
    await _sync_due(monitor)
    return response


@router.put("/{monitor_id}/channels", response_model=MonitorResponse)
async def replace_monitor_channels_route(
    monitor_id: UUID,
    body: MonitorChannelsRequest,
    context: AuthContext = Depends(limit_write),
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
    await _sync_due(monitor)
    return response


@router.put("/{monitor_id}/groups", response_model=MonitorResponse)
async def replace_monitor_groups_route(
    monitor_id: UUID,
    body: MonitorGroupsRequest,
    context: AuthContext = Depends(limit_write),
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
    await _sync_due(monitor)
    return response


async def _sync_due(monitor: Monitor) -> None:
    """Update the due set from the committed row. Redis errors do not fail the request."""
    await sync_due(monitor.id, monitor.next_expected_at, monitor.status)


async def _publish_alerts(monitor_id: UUID) -> None:
    """LPUSH a recovery event after the test ping commit. Redis errors do not fail the request."""
    if not redis_enabled():
        return
    try:
        async with session_factory() as session:
            await publish_unprocessed_alerts(session, monitor_id)
    except Exception:
        return


async def _monitor_response(
    session: AsyncSession,
    workspace_id: UUID,
    monitor: Monitor,
    now: datetime,
    *,
    reveal_secrets: bool,
) -> MonitorResponse:
    responses = await _monitor_responses(
        session,
        workspace_id,
        [monitor],
        now,
        reveal_secrets=reveal_secrets,
        ping_key=await _workspace_ping_key(session, workspace_id),
    )
    return responses[0]


async def _monitor_responses(
    session: AsyncSession,
    workspace_id: UUID,
    monitors: list[Monitor],
    now: datetime,
    *,
    reveal_secrets: bool,
    ping_key: str | None,
) -> list[MonitorResponse]:
    """Build every monitor body from one read of each related set."""
    await _refresh_expired(session, workspace_id, monitors)
    channel_ids = await channel_ids_by_monitor(session, monitors)
    group_ids = await group_ids_by_monitor(session, monitors)
    links = await links_for_monitors(session, monitors)
    running = await running_by_monitor(session, workspace_id, monitors, now)
    names = await project_names(
        session,
        workspace_id,
        [monitor.project_id for monitor in monitors if monitor.project_id is not None],
    )
    alert_channels = await alert_channels_by_monitor(session, workspace_id, monitors)
    return [
        to_monitor_response(
            monitor,
            channel_ids[monitor.id],
            group_ids[monitor.id],
            links[monitor.id],
            running[monitor.id],
            ping_key,
            reveal_secrets=reveal_secrets,
            project_name=names.get(monitor.project_id) if monitor.project_id is not None else None,
            alert_channels=alert_channels[monitor.id],
        )
        for monitor in monitors
    ]


async def _refresh_expired(
    session: AsyncSession,
    workspace_id: UUID,
    monitors: list[Monitor],
) -> None:
    """Load columns a flush expired, such as ``updated_at``, in one read.

    ``onupdate`` leaves that column expired until the next select. A later
    attribute read would try to load it outside the async greenlet.
    """
    expired = [monitor.id for monitor in monitors if sa_inspect(monitor).expired_attributes]
    if not expired:
        return
    await session.scalars(
        select(Monitor)
        .where(
            Monitor.workspace_id == workspace_id,
            Monitor.id.in_(expired),
        )
        .execution_options(populate_existing=True)
    )


async def _workspace_ping_key(session: AsyncSession, workspace_id: UUID) -> str | None:
    """The account ping key, or null when the account has not generated one.

    The value is a secret. This function does not log it.
    """
    return await session.scalar(select(Workspace.ping_key).where(Workspace.id == workspace_id))


async def _clone_slug(request: Request) -> str | None:
    """An empty body means no slug. A JSON body may send null or a new slug."""
    raw = await request.body()
    if not raw.strip():
        return None
    try:
        payload = MonitorCloneRequest.model_validate_json(raw)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc
    return payload.slug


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
    if isinstance(exc, (MonitorConflict, SlugConflict)):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    raise exc
