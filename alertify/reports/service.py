"""Claim one due workspace report and record it after the send.

Flushes and does not commit. The worker owns the transaction and the SMTP
send. ``claim_due_report`` holds the workspace row only until the caller
commits. ``try_report_lock`` takes a session advisory lock on a connection
the caller keeps open across SMTP, so the row lock can be released first.
``report_sent_period`` is written only by ``record_report_sent``.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from alertify.db.models.enums import MemberRole
from alertify.db.models.identity import User, Workspace, WorkspaceMember
from alertify.db.models.monitoring import Incident, Monitor, Project
from alertify.notifications.mail_html import render_report_html
from alertify.reports.format import UNGROUPED, ReportedMonitor, render_report
from alertify.reports.schedule import (
    as_utc,
    due_period_key,
    intersection_seconds,
    month_windows,
    monthly_period,
    weekly_period,
)


@dataclass(frozen=True)
class ReportEmail:
    workspace_id: uuid.UUID
    period_key: str
    recipient: str
    subject: str
    body: str
    html: str


@dataclass(frozen=True)
class DueReport:
    """One claimed workspace.

    ``email`` is None when the workspace is due on the clock but must not be
    sent: it has no monitors, or it has no owner. The marker is unchanged.
    """

    workspace_id: uuid.UUID
    email: ReportEmail | None


@dataclass(frozen=True)
class _CountedMonitor:
    monitor_id: uuid.UUID
    project_id: uuid.UUID | None
    reported: ReportedMonitor


async def claim_due_report(
    session: AsyncSession,
    now: datetime,
    *,
    exclude: set[uuid.UUID],
) -> DueReport | None:
    """Lock the next due workspace and build its email, if it should be sent.

    Returns None when nothing due remains. Does not change
    ``report_sent_period``. Does not commit.
    """
    moment = as_utc(now)
    workspace = await _lock_due_workspace(session, moment, exclude)
    if workspace is None:
        return None
    key = due_period_key(workspace.report, workspace.report_enabled_at, moment)
    if key is None or workspace.report_sent_period == key:
        await session.flush()
        return DueReport(workspace_id=workspace.id, email=None)
    email = await _build_email(session, workspace, moment, key)
    await session.flush()
    return DueReport(workspace_id=workspace.id, email=email)


async def record_report_sent(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    period_key: str,
) -> None:
    """Store the period key after the email has been sent. Does not commit."""
    workspace = await session.scalar(
        select(Workspace)
        .where(Workspace.id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if workspace is None or workspace.report_sent_period == period_key:
        await session.flush()
        return
    workspace.report_sent_period = period_key
    await session.flush()


async def try_report_lock(connection: AsyncConnection, workspace_id: uuid.UUID) -> bool:
    """Try the session advisory lock on ``connection``. Does not commit.

    The caller keeps ``connection`` open across SMTP and then calls
    ``release_report_lock`` on that same connection. Commit of the caller's
    row-lock transaction does not release this lock.
    """
    locked = await connection.scalar(
        text("SELECT pg_try_advisory_lock(CAST(:key AS bigint))"),
        {"key": _lock_key(workspace_id)},
    )
    return bool(locked)


async def release_report_lock(connection: AsyncConnection, workspace_id: uuid.UUID) -> None:
    """Release the advisory lock on ``connection``. Does not commit."""
    await connection.execute(
        text("SELECT pg_advisory_unlock(CAST(:key AS bigint))"),
        {"key": _lock_key(workspace_id)},
    )


async def _lock_due_workspace(
    session: AsyncSession,
    now: datetime,
    exclude: set[uuid.UUID],
) -> Workspace | None:
    weekly_due, weekly_key = weekly_period(now)
    monthly_due, monthly_key = monthly_period(now)
    clauses = []
    if weekly_due <= now:
        clauses.append(_due_clause("weekly", weekly_due, weekly_key))
    if monthly_due <= now:
        clauses.append(_due_clause("monthly", monthly_due, monthly_key))
    if not clauses:
        return None
    statement = select(Workspace).where(or_(*clauses))
    if exclude:
        statement = statement.where(Workspace.id.notin_(list(exclude)))
    return await session.scalar(
        statement.order_by(Workspace.id.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )


def _due_clause(report: str, due: datetime, period_key: str):
    return and_(
        Workspace.report == report,
        Workspace.report_enabled_at.is_not(None),
        Workspace.report_enabled_at <= due,
        or_(
            Workspace.report_sent_period.is_(None),
            Workspace.report_sent_period != period_key,
        ),
    )


async def _build_email(
    session: AsyncSession,
    workspace: Workspace,
    now: datetime,
    period_key: str,
) -> ReportEmail | None:
    monitors = list(
        await session.scalars(select(Monitor).where(Monitor.workspace_id == workspace.id))
    )
    if not monitors:
        return None
    recipient = await session.scalar(
        select(User.email)
        .join(WorkspaceMember, WorkspaceMember.user_id == User.id)
        .where(
            WorkspaceMember.workspace_id == workspace.id,
            WorkspaceMember.role == MemberRole.OWNER.value,
        )
        .order_by(WorkspaceMember.created_at.asc(), WorkspaceMember.id.asc())
        .limit(1)
    )
    if recipient is None:
        return None
    projects = list(
        await session.scalars(select(Project).where(Project.workspace_id == workspace.id))
    )
    (current_start, current_end), (previous_start, previous_end) = month_windows(now)
    incidents = list(
        await session.scalars(
            select(Incident).where(
                Incident.workspace_id == workspace.id,
                Incident.started_at < current_end,
                or_(
                    Incident.resolved_at.is_(None),
                    Incident.resolved_at > previous_start,
                ),
            )
        )
    )
    counted = _counted_monitors(
        monitors,
        incidents,
        now,
        current_start,
        current_end,
        previous_start,
        previous_end,
    )
    groups = _groups(counted, projects)
    subject, body = render_report(workspace.report, groups)
    return ReportEmail(
        workspace_id=workspace.id,
        period_key=period_key,
        recipient=recipient,
        subject=subject,
        body=body,
        html=render_report_html(workspace.report, groups),
    )


def _counted_monitors(
    monitors: list[Monitor],
    incidents: list[Incident],
    now: datetime,
    current_start: datetime,
    current_end: datetime,
    previous_start: datetime,
    previous_end: datetime,
) -> list[_CountedMonitor]:
    by_monitor: dict[uuid.UUID, list[Incident]] = {}
    for incident in incidents:
        by_monitor.setdefault(incident.monitor_id, []).append(incident)
    rows: list[_CountedMonitor] = []
    for monitor in monitors:
        current_count, current_seconds = _totals(
            by_monitor.get(monitor.id, []),
            now,
            current_start,
            current_end,
        )
        previous_count, previous_seconds = _totals(
            by_monitor.get(monitor.id, []),
            now,
            previous_start,
            previous_end,
        )
        rows.append(
            _CountedMonitor(
                monitor_id=monitor.id,
                project_id=monitor.project_id,
                reported=ReportedMonitor(
                    name=monitor.name,
                    status=monitor.status,
                    current_count=current_count,
                    current_seconds=current_seconds,
                    previous_count=previous_count,
                    previous_seconds=previous_seconds,
                ),
            )
        )
    return rows


def _totals(
    incidents: list[Incident],
    now: datetime,
    window_start: datetime,
    window_end: datetime,
) -> tuple[int, int]:
    count = 0
    seconds = 0
    for incident in incidents:
        ended = incident.resolved_at if incident.resolved_at is not None else now
        overlap, counts = intersection_seconds(
            incident.started_at,
            ended,
            window_start,
            window_end,
        )
        if not counts:
            continue
        count += 1
        seconds += overlap
    return count, seconds


def _groups(
    rows: list[_CountedMonitor],
    projects: list[Project],
) -> list[tuple[str, list[ReportedMonitor]]]:
    project_by_id = {project.id: project for project in projects}
    grouped: dict[uuid.UUID, list[_CountedMonitor]] = {}
    ungrouped: list[_CountedMonitor] = []
    for row in rows:
        project = project_by_id.get(row.project_id) if row.project_id is not None else None
        if project is None:
            ungrouped.append(row)
            continue
        grouped.setdefault(project.id, []).append(row)
    ordered = sorted(
        (project_by_id[project_id] for project_id in grouped),
        key=lambda project: (project.name, project.id),
    )
    groups: list[tuple[str, list[ReportedMonitor]]] = []
    for project in ordered:
        monitors = sorted(grouped[project.id], key=lambda row: (row.reported.name, row.monitor_id))
        groups.append((project.name, [row.reported for row in monitors]))
    if ungrouped:
        ungrouped.sort(key=lambda row: (row.reported.name, row.monitor_id))
        groups.append((UNGROUPED, [row.reported for row in ungrouped]))
    return groups


def _lock_key(workspace_id: uuid.UUID) -> int:
    """Signed 64-bit key from the workspace id. Postgres advisory locks use bigint."""
    return int.from_bytes(workspace_id.bytes[:8], "big", signed=True)
