"""Create, update, pause, and resume heartbeat monitors.

Status changes live in ``alertify.monitors.status``. This module flushes and
does not commit.
"""

import re
import secrets
import uuid
from datetime import datetime

from sqlalchemy import any_, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.badges import ensure_monitor_badge, ensure_tag_badges
from alertify.db.models.enums import CheckType, KeywordNoMatch, MonitorStatus, ScheduleType
from alertify.db.models.monitoring import Monitor, Project
from alertify.monitors.errors import InvalidMonitor, MonitorNotFound, ProjectNotFound, SlugConflict
from alertify.monitors.schedule import (
    CronSchedule,
    IntervalSchedule,
    interval_deadline,
    interval_of_seconds,
    next_deadline,
    parse_schedule,
    validate_grace,
)
from alertify.monitors.slug import is_legal_slug
from alertify.monitors.status import begin, mark_paused, mark_resumed
from alertify.plans import (
    MonitorCapacity,
    ScheduleAllowance,
    enforce_plan,
    minimum_interval_seconds,
)

_NAME_MAX = 200
_DESCRIPTION_MAX = 2000
_KEYWORD_MAX = 2000
_TAG_MAX = 32
_TAG_LIMIT = 10
_TAG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_PING_TOKEN_ATTEMPTS = 4  # first insert, then up to 3 new tokens
_PING_TOKEN_CONSTRAINT = "uq_monitors_ping_token"
_SLUG_UNIQUE = "uq_monitors_workspace_id_slug"
_PROJECT_REQUIRED = "A monitor must belong to a project"
_SLUG_GRACE_SECONDS = 300
_SLUG_MESSAGE = (
    "Slug must be 1 to 100 characters: lowercase letters, digits, underscores, and hyphens."
)


class _UnsetType:
    pass


_UNSET = _UnsetType()


async def create_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    name: str,
    grace_period_seconds: int,
    project_id: uuid.UUID | None,
    tags: list[str],
    schedule: object,
    now: datetime,
    only_post: bool = True,
    description: str | None = None,
    slug: str | None = None,
    keyword_filtering: bool = False,
    failure_keywords: str = "",
    success_keywords: str = "",
    start_keywords: str = "",
    keyword_no_match: str = KeywordNoMatch.FAILURE.value,
) -> Monitor:
    """Insert a heartbeat monitor and its badge. An interval waits for the first ping.

    The workspace plan is checked for capacity, then for the schedule.
    Each tag gets a badge when that workspace does not have one yet.
    Status stays new and no event is written. ``only_post`` defaults to true,
    so GET and HEAD do not record until it is turned off. ``description`` is an
    optional runbook. Blank and whitespace-only are stored as null. The text
    is not logged. ``slug`` is stored only when the monitor has a project.
    Omit it, or send one without a project, and the stored value is null.
    Keyword filtering defaults to off, with three empty lists and
    ``keyword_no_match`` failure. The lists are stored as given.
    """
    cleaned_name = _require_name(name)
    cleaned_tags = _normalize_tags(tags)
    grace = validate_grace(grace_period_seconds)
    parsed = _coerce_schedule(schedule)
    stored_slug = _slug_for_project(project_id, slug)
    if project_id is not None:
        await _require_project(session, workspace_id, project_id)

    await enforce_plan(session, workspace_id, MonitorCapacity())
    await enforce_plan(session, workspace_id, ScheduleAllowance(parsed, now))

    monitor = Monitor(
        workspace_id=workspace_id,
        project_id=project_id,
        name=cleaned_name,
        check_type=CheckType.HEARTBEAT.value,
        grace_period_seconds=grace,
        tags=cleaned_tags,
        channels_customized=False,
        only_post=_require_only_post(only_post),
        description=_normalize_description(description),
        slug=stored_slug,
        keyword_filtering=_require_keyword_filtering(keyword_filtering),
        failure_keywords=_require_keyword_list(failure_keywords),
        success_keywords=_require_keyword_list(success_keywords),
        start_keywords=_require_keyword_list(start_keywords),
        keyword_no_match=_require_keyword_no_match(keyword_no_match),
        ping_token=secrets.token_urlsafe(32),
    )
    begin(monitor)
    _apply_schedule(monitor, parsed)
    if isinstance(parsed, CronSchedule):
        monitor.next_expected_at = next_deadline(parsed, now, grace)
    else:
        monitor.next_expected_at = None
    await _insert_with_unique_token(session, monitor)
    await session.refresh(monitor)
    tags = list(monitor.tags)
    await ensure_monitor_badge(session, monitor)
    await ensure_tag_badges(session, monitor.workspace_id, tags)
    await session.refresh(monitor)
    return monitor


async def create_slug_monitor(
    session: AsyncSession,
    project: Project,
    slug: str,
    now: datetime,
) -> Monitor:
    """Insert the monitor a slug ping creates when ``create=1`` finds none.

    The name and slug are the slug. The schedule is an interval of the plan
    minimum. Grace is 300 seconds. Tags are empty, ``only_post`` is true, the
    description is null, and the channel set stays the default set. The monitor
    gets its own ping token and badge. Capacity is checked by ``create_monitor``.
    The request that inserts this monitor still records its ping.
    """
    cleaned = _require_slug(slug)
    if cleaned is None:
        raise InvalidMonitor(_SLUG_MESSAGE)
    seconds = await minimum_interval_seconds(session, project.workspace_id)
    return await create_monitor(
        session,
        project.workspace_id,
        name=cleaned,
        grace_period_seconds=_SLUG_GRACE_SECONDS,
        project_id=project.id,
        tags=[],
        schedule=interval_of_seconds(seconds),
        now=now,
        only_post=True,
        description=None,
        slug=cleaned,
    )


async def get_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
) -> Monitor:
    """Return the monitor in this workspace, or the same error as a missing id."""
    monitor = await session.scalar(
        select(Monitor).where(
            Monitor.id == monitor_id,
            Monitor.workspace_id == workspace_id,
        )
    )
    if monitor is None:
        raise MonitorNotFound
    return monitor


def require_assigned_project(project_id: uuid.UUID | None) -> uuid.UUID:
    """A new monitor from the API has a project. Null is rejected."""
    if project_id is None:
        raise InvalidMonitor(_PROJECT_REQUIRED)
    return project_id


async def get_monitor_by_reference(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    reference: str,
) -> Monitor:
    """Resolve a monitor UUID or a ping token in this workspace.

    A string that parses as a UUID is only an id lookup. Anything else is a
    ping token lookup. A miss is the same error as a missing id. The token
    is not logged.
    """
    monitor_id = _uuid_or_none(reference)
    if monitor_id is not None:
        return await get_monitor(session, workspace_id, monitor_id)
    monitor = await session.scalar(
        select(Monitor).where(
            Monitor.workspace_id == workspace_id,
            Monitor.ping_token == reference,
        )
    )
    if monitor is None:
        raise MonitorNotFound
    return monitor


async def list_monitors(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    project_id: uuid.UUID | None = None,
    tag: str | None = None,
) -> list[Monitor]:
    """List workspace monitors, newest first. A tag is normalized like a write."""
    normalized_tag = _normalize_tag(tag) if tag is not None else None
    if project_id is not None:
        await _require_project(session, workspace_id, project_id)

    statement = select(Monitor).where(Monitor.workspace_id == workspace_id)
    if project_id is not None:
        statement = statement.where(Monitor.project_id == project_id)
    if normalized_tag is not None:
        statement = statement.where(literal(normalized_tag) == any_(Monitor.tags))
    statement = statement.order_by(Monitor.created_at.desc(), Monitor.id.desc())
    return list(await session.scalars(statement))


async def update_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    *,
    now: datetime,
    name: str | None | _UnsetType = _UNSET,
    grace_period_seconds: int | None | _UnsetType = _UNSET,
    project_id: uuid.UUID | None | _UnsetType = _UNSET,
    tags: list[str] | None | _UnsetType = _UNSET,
    schedule: object | None = _UNSET,
    only_post: bool | _UnsetType = _UNSET,
    description: str | None | _UnsetType = _UNSET,
    slug: str | None | _UnsetType = _UNSET,
    keyword_filtering: bool | _UnsetType = _UNSET,
    failure_keywords: str | _UnsetType = _UNSET,
    success_keywords: str | _UnsetType = _UNSET,
    start_keywords: str | _UnsetType = _UNSET,
    keyword_no_match: str | _UnsetType = _UNSET,
) -> Monitor:
    """Apply the fields that were sent. Omitted fields stay as they are.

    ``project_id=None`` is rejected. Moving to another project in the
    workspace keeps the slug and the ping token. Status is left unchanged.
    A paused monitor keeps ``next_expected_at`` null when its schedule or
    grace changes. A schedule is checked against the plan only when the
    stored schedule changes. Saving tags creates a badge for each tag that
    does not have one yet. Status is not changed and no event is written
    here. An omitted ``only_post`` leaves the stored flag as it is. An
    omitted ``description`` leaves the stored runbook. ``None`` or a blank
    string clears it. The text is not logged. An omitted ``slug`` leaves
    the stored slug. Sending the stored slug, including null when it is
    null, changes nothing. Any other slug value is rejected. An omitted
    keyword field leaves that stored value. A present list is stored as
    given, including an empty string.
    """
    monitor = await get_monitor(session, workspace_id, monitor_id)
    new_only_post = _UNSET if isinstance(only_post, _UnsetType) else _require_only_post(only_post)
    new_filtering = (
        _UNSET
        if isinstance(keyword_filtering, _UnsetType)
        else _require_keyword_filtering(keyword_filtering)
    )
    new_failure = (
        _UNSET if isinstance(failure_keywords, _UnsetType) else _require_keyword_list(failure_keywords)
    )
    new_success = (
        _UNSET if isinstance(success_keywords, _UnsetType) else _require_keyword_list(success_keywords)
    )
    new_start = (
        _UNSET if isinstance(start_keywords, _UnsetType) else _require_keyword_list(start_keywords)
    )
    new_no_match = (
        _UNSET
        if isinstance(keyword_no_match, _UnsetType)
        else _require_keyword_no_match(keyword_no_match)
    )
    new_description = (
        _UNSET if isinstance(description, _UnsetType) else _normalize_description(description)
    )
    new_name = _UNSET if isinstance(name, _UnsetType) else _require_name(name)
    new_grace = (
        _UNSET
        if isinstance(grace_period_seconds, _UnsetType)
        else validate_grace(grace_period_seconds)
    )
    new_tags = _UNSET if isinstance(tags, _UnsetType) else _normalize_tags(tags)
    new_schedule = _UNSET if schedule is _UNSET else _coerce_schedule(schedule)
    new_slug = _UNSET if isinstance(slug, _UnsetType) else _require_slug(slug)
    if not isinstance(project_id, _UnsetType):
        if project_id is None:
            raise InvalidMonitor(_PROJECT_REQUIRED)
        await _require_project(session, workspace_id, project_id)
    if not isinstance(new_slug, _UnsetType) and new_slug != monitor.slug:
        raise InvalidMonitor("Slug cannot be changed")
    if isinstance(new_schedule, (IntervalSchedule, CronSchedule)) and not _same_schedule(
        monitor, new_schedule
    ):
        await enforce_plan(session, workspace_id, ScheduleAllowance(new_schedule, now))

    if isinstance(new_name, str):
        monitor.name = new_name
    if isinstance(new_tags, list):
        monitor.tags = new_tags
    if not isinstance(project_id, _UnsetType):
        monitor.project_id = project_id
    if isinstance(new_schedule, (IntervalSchedule, CronSchedule)):
        _apply_schedule(monitor, new_schedule)
    if isinstance(new_grace, int):
        monitor.grace_period_seconds = new_grace
    if isinstance(new_only_post, bool):
        monitor.only_post = new_only_post
    if isinstance(new_filtering, bool):
        monitor.keyword_filtering = new_filtering
    if isinstance(new_failure, str):
        monitor.failure_keywords = new_failure
    if isinstance(new_success, str):
        monitor.success_keywords = new_success
    if isinstance(new_start, str):
        monitor.start_keywords = new_start
    if isinstance(new_no_match, str):
        monitor.keyword_no_match = new_no_match
    if not isinstance(new_description, _UnsetType):
        monitor.description = new_description
    if schedule is not _UNSET or not isinstance(grace_period_seconds, _UnsetType):
        monitor.next_expected_at = _deadline_after_schedule_change(monitor, now)

    await session.flush()
    if isinstance(new_tags, list):
        await ensure_tag_badges(session, monitor.workspace_id, new_tags)
    await session.refresh(monitor)
    return monitor


async def delete_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
) -> None:
    """Delete the monitor. Pings, incidents, events, channel rows, and its badge cascade."""
    monitor = await get_monitor(session, workspace_id, monitor_id)
    await session.delete(monitor)
    await session.flush()


async def pause_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    *,
    now: datetime,
) -> Monitor:
    """Pause a monitor that is not already paused and record a processed event."""
    monitor = await get_monitor(session, workspace_id, monitor_id)
    await mark_paused(session, monitor, now)
    await session.refresh(monitor)
    return monitor


async def resume_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    *,
    now: datetime,
) -> Monitor:
    """Resume a paused monitor and record a processed event.

    An open incident resumes down with no deadline. A monitor that has never
    pinged resumes new. Anything else resumes up, with a fresh window from
    ``now``.
    """
    monitor = await get_monitor(session, workspace_id, monitor_id)
    await mark_resumed(session, monitor, now)
    await session.refresh(monitor)
    return monitor


def _normalize_description(value: object) -> str | None:
    """Blank and whitespace-only become null. The text is not logged."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidMonitor("Description must be a string.")
    trimmed = value.strip()
    if not trimmed:
        return None
    if len(trimmed) > _DESCRIPTION_MAX:
        raise InvalidMonitor("Description must be at most 2000 characters.")
    return trimmed


def _coerce_schedule(schedule: object) -> IntervalSchedule | CronSchedule:
    if isinstance(schedule, IntervalSchedule):
        return schedule
    return parse_schedule(schedule)


def _slug_for_project(project_id: uuid.UUID | None, slug: str | None) -> str | None:
    """Store a slug only on a monitor that has a project. An illegal slug raises."""
    cleaned = _require_slug(slug)
    if project_id is None:
        return None
    return cleaned


def _require_slug(value: object) -> str | None:
    if value is None:
        return None
    if not is_legal_slug(value):
        raise InvalidMonitor(_SLUG_MESSAGE)
    return value


def _require_only_post(value: object) -> bool:
    if type(value) is not bool:
        raise InvalidMonitor("only_post must be true or false.")
    return value


def _require_keyword_filtering(value: object) -> bool:
    if type(value) is not bool:
        raise InvalidMonitor("keyword_filtering must be true or false.")
    return value


def _require_keyword_list(value: object) -> str:
    """Keep the list text. Matching trims each comma-separated piece later."""
    if not isinstance(value, str):
        raise InvalidMonitor("Keyword list must be a string.")
    if len(value) > _KEYWORD_MAX:
        raise InvalidMonitor("Keyword list must be at most 2000 characters.")
    return value


def _require_keyword_no_match(value: object) -> str:
    if value not in (KeywordNoMatch.FAILURE.value, KeywordNoMatch.IGNORE.value):
        raise InvalidMonitor("keyword_no_match must be failure or ignore.")
    return str(value)


def _require_name(name: object) -> str:
    if not isinstance(name, str):
        raise InvalidMonitor("Name must be a string.")
    trimmed = name.strip()
    if not trimmed or len(trimmed) > _NAME_MAX:
        raise InvalidMonitor("Name must be between 1 and 200 characters.")
    return trimmed


def _normalize_tags(values: object) -> list[str]:
    if not isinstance(values, list):
        raise InvalidMonitor("Tags must be a list.")
    if len(values) > _TAG_LIMIT:
        raise InvalidMonitor("A monitor can have at most 10 tags.")
    tags: list[str] = []
    seen: set[str] = set()
    for value in values:
        tag = _normalize_tag(value)
        if tag in seen:
            raise InvalidMonitor("Tags must be unique.")
        seen.add(tag)
        tags.append(tag)
    return tags


def _normalize_tag(value: object) -> str:
    if not isinstance(value, str):
        raise InvalidMonitor("Tag must be a string.")
    tag = value.strip().lower()
    if len(tag) < 1 or len(tag) > _TAG_MAX or _TAG_PATTERN.fullmatch(tag) is None:
        raise InvalidMonitor(
            "Tag must be 1 to 32 characters: lowercase letters, digits, and single hyphens."
        )
    return tag


def _same_schedule(monitor: Monitor, schedule: IntervalSchedule | CronSchedule) -> bool:
    """True when saving ``schedule`` would leave the stored schedule as it is."""
    if isinstance(schedule, IntervalSchedule):
        return (
            monitor.schedule_type == ScheduleType.INTERVAL.value
            and monitor.interval_seconds == schedule.interval_seconds
        )
    return (
        monitor.schedule_type == ScheduleType.CRON.value
        and monitor.cron_expression == schedule.expression
        and monitor.timezone == schedule.timezone
    )


def _apply_schedule(monitor: Monitor, schedule: IntervalSchedule | CronSchedule) -> None:
    if isinstance(schedule, IntervalSchedule):
        monitor.schedule_type = ScheduleType.INTERVAL.value
        monitor.interval_seconds = schedule.interval_seconds
        monitor.cron_expression = None
        monitor.timezone = None
        return
    monitor.schedule_type = ScheduleType.CRON.value
    monitor.interval_seconds = None
    monitor.cron_expression = schedule.expression
    monitor.timezone = schedule.timezone


def _deadline_after_schedule_change(monitor: Monitor, now: datetime) -> datetime | None:
    if monitor.status == MonitorStatus.PAUSED.value:
        return None
    grace = monitor.grace_period_seconds
    if monitor.schedule_type == ScheduleType.CRON.value:
        return next_deadline(_cron_schedule(monitor), now, grace)
    if monitor.last_ping_at is None:
        return None
    return interval_deadline(_interval_seconds(monitor), monitor.last_ping_at, grace)


def _cron_schedule(monitor: Monitor) -> CronSchedule:
    if monitor.cron_expression is None or monitor.timezone is None:
        raise InvalidMonitor("Cron schedule requires expression and timezone.")
    return CronSchedule(expression=monitor.cron_expression, timezone=monitor.timezone)


def _interval_seconds(monitor: Monitor) -> int:
    if monitor.interval_seconds is None:
        raise InvalidMonitor("Interval must be a whole number of seconds.")
    return monitor.interval_seconds


async def _require_project(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    found = await session.scalar(
        select(Project.id).where(
            Project.id == project_id,
            Project.workspace_id == workspace_id,
        )
    )
    if found is None:
        raise ProjectNotFound


async def _insert_with_unique_token(session: AsyncSession, monitor: Monitor) -> None:
    last_error: IntegrityError | None = None
    for attempt in range(_PING_TOKEN_ATTEMPTS):
        if attempt:
            monitor.ping_token = secrets.token_urlsafe(32)
        try:
            async with session.begin_nested():
                session.add(monitor)
                await session.flush()
            return
        except IntegrityError as exc:
            if monitor in session:
                session.expunge(monitor)
            last_error = exc
            constraint = _constraint_name(exc)
            if constraint == _SLUG_UNIQUE:
                raise SlugConflict from exc
            if (
                constraint != _PING_TOKEN_CONSTRAINT
                or attempt == _PING_TOKEN_ATTEMPTS - 1
            ):
                raise
    if last_error is not None:
        raise last_error


def _constraint_name(exc: IntegrityError) -> str | None:
    orig = getattr(exc, "orig", None)
    seen: set[int] = set()
    while orig is not None and id(orig) not in seen:
        seen.add(id(orig))
        name = getattr(orig, "constraint_name", None)
        if name:
            return str(name)
        orig = getattr(orig, "orig", None) or getattr(orig, "__cause__", None)
    text = str(exc.orig) if exc.orig is not None else str(exc)
    if _SLUG_UNIQUE in text:
        return _SLUG_UNIQUE
    if _PING_TOKEN_CONSTRAINT in text:
        return _PING_TOKEN_CONSTRAINT
    return None


def _uuid_or_none(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError):
        return None
