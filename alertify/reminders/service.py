"""Claim one due down reminder and record it after the send.

Flushes and does not commit. The worker owns the transaction and the SMTP
send. ``claim_due_reminder`` holds the workspace row only until the caller
commits. ``try_reminder_lock`` takes a session advisory lock on a connection
the caller keeps open across SMTP, so the row lock can be released first.
``reminder_sent_at`` is written only by ``record_reminder_sent``.

This pass writes no event, notification, or channel row.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from alertify.db.models.enums import MemberRole, MonitorStatus, ReminderCadence
from alertify.db.models.identity import User, Workspace, WorkspaceMember
from alertify.db.models.monitoring import Incident, Monitor, Project
from alertify.notifications.mail_html import render_reminder_html
from alertify.reminders.format import render_reminder
from alertify.reminders.schedule import as_utc, interval_for, is_due, whole_seconds
from alertify.reports.format import UNGROUPED


@dataclass(frozen=True)
class ReminderEmail:
    workspace_id: uuid.UUID
    recipient: str
    subject: str
    body: str
    html: str
    sent_at: datetime


@dataclass(frozen=True)
class DueReminder:
    """One claimed workspace.

    ``email`` is None when the workspace was a candidate but must not be
    sent: nothing is down, the outage is younger than the interval, or there
    is no owner. ``reminder_sent_at`` stays unchanged.
    """

    workspace_id: uuid.UUID
    email: ReminderEmail | None


@dataclass(frozen=True)
class _ListedMonitor:
    monitor_id: uuid.UUID
    name: str
    project: str
    started_at: datetime
    seconds: int


async def claim_due_reminder(
    session: AsyncSession,
    now: datetime,
    *,
    exclude: set[uuid.UUID],
) -> DueReminder | None:
    """Lock the next candidate workspace and build its email when it is due.

    Returns None when no candidate remains. Does not change
    ``reminder_sent_at``. Does not commit. A candidate that is not due yet,
    or that has nothing to list, comes back with ``email`` None so the
    caller can skip it without using up the one send.
    """
    moment = as_utc(now)
    workspace = await _lock_candidate(session, moment, exclude)
    if workspace is None:
        return None
    listed = await _listed_monitors(session, workspace.id, moment)
    earliest = min((row.started_at for row in listed), default=None)
    if not listed or not is_due(
        workspace.reminder,
        workspace.reminder_enabled_at,
        workspace.reminder_sent_at,
        earliest,
        moment,
    ):
        await session.flush()
        return DueReminder(workspace_id=workspace.id, email=None)
    recipient = await _owner_email(session, workspace.id)
    if recipient is None:
        await session.flush()
        return DueReminder(workspace_id=workspace.id, email=None)
    ordered = sorted(listed, key=lambda row: (-row.seconds, row.name, row.monitor_id))
    rows = [(row.name, row.project, row.seconds) for row in ordered]
    subject, body = render_reminder(rows)
    await session.flush()
    return DueReminder(
        workspace_id=workspace.id,
        email=ReminderEmail(
            workspace_id=workspace.id,
            recipient=recipient,
            subject=subject,
            body=body,
            html=render_reminder_html(subject, rows),
            sent_at=moment,
        ),
    )


async def record_reminder_sent(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    sent_at: datetime,
) -> None:
    """Store the pass time after the email has been sent. Does not commit.

    A timestamp already at or after ``sent_at`` is left where it is.
    """
    moment = as_utc(sent_at)
    workspace = await session.scalar(
        select(Workspace)
        .where(Workspace.id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if workspace is None:
        await session.flush()
        return
    current = workspace.reminder_sent_at
    if current is not None and as_utc(current) >= moment:
        await session.flush()
        return
    workspace.reminder_sent_at = moment
    await session.flush()


async def try_reminder_lock(connection: AsyncConnection, workspace_id: uuid.UUID) -> bool:
    """Try the session advisory lock on ``connection``. Does not commit.

    The caller keeps ``connection`` open across SMTP and then calls
    ``release_reminder_lock`` on that same connection. Commit of the caller's
    row-lock transaction does not release this lock. The key is not the
    report lock.
    """
    locked = await connection.scalar(
        text("SELECT pg_try_advisory_lock(CAST(:key AS bigint))"),
        {"key": _lock_key(workspace_id)},
    )
    return bool(locked)


async def release_reminder_lock(connection: AsyncConnection, workspace_id: uuid.UUID) -> None:
    """Release the advisory lock on ``connection``. Does not commit."""
    await connection.execute(
        text("SELECT pg_advisory_unlock(CAST(:key AS bigint))"),
        {"key": _lock_key(workspace_id)},
    )


async def _lock_candidate(
    session: AsyncSession,
    now: datetime,
    exclude: set[uuid.UUID],
) -> Workspace | None:
    clauses = []
    for reminder in (ReminderCadence.HOURLY.value, ReminderCadence.DAILY.value):
        span = interval_for(reminder)
        if span is None:
            continue
        clauses.append(_candidate_clause(reminder, now - span))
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


def _candidate_clause(reminder: str, cutoff: datetime):
    """Necessary column check. An open incident can still push the anchor later."""
    return and_(
        Workspace.reminder == reminder,
        Workspace.reminder_enabled_at.is_not(None),
        Workspace.reminder_enabled_at <= cutoff,
        or_(
            Workspace.reminder_sent_at.is_(None),
            Workspace.reminder_sent_at <= cutoff,
        ),
    )


async def _listed_monitors(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    now: datetime,
) -> list[_ListedMonitor]:
    rows = (
        await session.execute(
            select(Monitor, Incident)
            .join(Incident, Incident.monitor_id == Monitor.id)
            .where(
                Monitor.workspace_id == workspace_id,
                Monitor.status == MonitorStatus.DOWN.value,
                Incident.workspace_id == workspace_id,
                Incident.resolved_at.is_(None),
            )
        )
    ).all()
    if not rows:
        return []
    project_ids = {monitor.project_id for monitor, _incident in rows if monitor.project_id is not None}
    project_names: dict[uuid.UUID, str] = {}
    if project_ids:
        projects = await session.scalars(
            select(Project).where(
                Project.workspace_id == workspace_id,
                Project.id.in_(list(project_ids)),
            )
        )
        project_names = {project.id: project.name for project in projects}
    listed: list[_ListedMonitor] = []
    for monitor, incident in rows:
        project = UNGROUPED
        if monitor.project_id is not None:
            project = project_names.get(monitor.project_id, UNGROUPED)
        listed.append(
            _ListedMonitor(
                monitor_id=monitor.id,
                name=monitor.name,
                project=project,
                started_at=incident.started_at,
                seconds=whole_seconds(incident.started_at, now),
            )
        )
    return listed


async def _owner_email(session: AsyncSession, workspace_id: uuid.UUID) -> str | None:
    """Account address of the earliest owner, by membership created_at then id."""
    return await session.scalar(
        select(User.email)
        .join(WorkspaceMember, WorkspaceMember.user_id == User.id)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.role == MemberRole.OWNER.value,
        )
        .order_by(WorkspaceMember.created_at.asc(), WorkspaceMember.id.asc())
        .limit(1)
    )


def _lock_key(workspace_id: uuid.UUID) -> int:
    """Signed 64-bit key from the last 8 bytes of the workspace id.

    The report lock uses the first 8 bytes. A report send and a reminder
    send for the same workspace do not share this lock.
    """
    return int.from_bytes(workspace_id.bytes[8:], "big", signed=True)
