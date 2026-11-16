"""Create badge rows and resolve a public token to a label and status.

Functions flush and do not commit. They do not write events and they do not
change monitor status. The token is a credential: it is not logged.
"""

import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import any_, func, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.badges.errors import BadgeNotFound
from alertify.db.models.enums import BadgeKind, MonitorStatus
from alertify.db.models.monitoring import Badge, Monitor, Project

STATUS_UP = "up"
STATUS_DOWN = "down"
STATUS_NONE = "no monitors"

_TOKEN_ATTEMPTS = 4
_TOKEN_UNIQUE = "uq_badges_token"
_MONITOR_UNIQUE = "uq_badges_monitor_id"
_PROJECT_UNIQUE = "uq_badges_project_id"
_TAG_UNIQUE = "uq_badges_workspace_id_tag"
_OWNER_UNIQUES = frozenset({_MONITOR_UNIQUE, _PROJECT_UNIQUE, _TAG_UNIQUE})


@dataclass(frozen=True)
class BadgeView:
    label: str
    status: str


@dataclass(frozen=True)
class TagBadgeLink:
    tag: str
    token: str


@dataclass(frozen=True)
class MonitorBadgeLink:
    token: str
    tag_badges: tuple[TagBadgeLink, ...]


def _new_token() -> str:
    token = secrets.token_urlsafe(32)
    if len(token) < 32 or token != token.strip():
        raise RuntimeError("Badge token generator returned a short token")
    return token


async def ensure_monitor_badge(session: AsyncSession, monitor: Monitor) -> Badge:
    """Insert this monitor's badge when it does not exist yet."""
    existing = await session.scalar(
        select(Badge).where(
            Badge.workspace_id == monitor.workspace_id,
            Badge.monitor_id == monitor.id,
        )
    )
    if existing is not None:
        return existing
    return await _insert_badge(
        session,
        Badge(
            workspace_id=monitor.workspace_id,
            token=_new_token(),
            kind=BadgeKind.MONITOR.value,
            monitor_id=monitor.id,
        ),
    )


async def ensure_project_badge(session: AsyncSession, project: Project) -> Badge:
    """Insert this project's badge when it does not exist yet."""
    existing = await session.scalar(
        select(Badge).where(
            Badge.workspace_id == project.workspace_id,
            Badge.project_id == project.id,
        )
    )
    if existing is not None:
        return existing
    return await _insert_badge(
        session,
        Badge(
            workspace_id=project.workspace_id,
            token=_new_token(),
            kind=BadgeKind.PROJECT.value,
            project_id=project.id,
        ),
    )


async def ensure_tag_badges(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    tags: list[str],
) -> list[Badge]:
    """Insert a badge for each tag that does not have one yet, in tag order.

    A tag that already has a badge is left as it is. An empty list inserts nothing.
    """
    if not tags:
        return []
    found = {
        badge.tag: badge
        for badge in await session.scalars(
            select(Badge).where(
                Badge.workspace_id == workspace_id,
                Badge.kind == BadgeKind.TAG.value,
                Badge.tag.in_(tags),
            )
        )
        if badge.tag is not None
    }
    ordered: list[Badge] = []
    for tag in tags:
        badge = found.get(tag)
        if badge is None:
            badge = await _insert_badge(
                session,
                Badge(
                    workspace_id=workspace_id,
                    token=_new_token(),
                    kind=BadgeKind.TAG.value,
                    tag=tag,
                ),
            )
            found[tag] = badge
        ordered.append(badge)
    return ordered


async def resolve_badge(session: AsyncSession, token: str) -> BadgeView:
    """Return the label and status for this token.

    An unknown token raises BadgeNotFound. The token is not included in the error.
    A monitor badge follows that one monitor. A project or tag badge is down
    when any matching monitor is down, up when every match is new, up, or
    paused, and ``no monitors`` when nothing matches.
    """
    badge = await session.scalar(select(Badge).where(Badge.token == token))
    if badge is None:
        raise BadgeNotFound
    if badge.kind == BadgeKind.MONITOR.value:
        return await _monitor_view(session, badge)
    if badge.kind == BadgeKind.PROJECT.value:
        return await _project_view(session, badge)
    if badge.kind == BadgeKind.TAG.value:
        return await _tag_view(session, badge)
    raise BadgeNotFound


async def links_for_monitors(
    session: AsyncSession,
    monitors: Sequence[Monitor],
) -> dict[uuid.UUID, MonitorBadgeLink]:
    """Badge token and tag badge tokens for monitors already in this session.

    Tag links follow each monitor's tag order. A missing row is a broken
    invariant: create and tag saves insert the badges.
    """
    if not monitors:
        return {}
    workspace_ids = {monitor.workspace_id for monitor in monitors}
    monitor_ids = [monitor.id for monitor in monitors]
    monitor_badges = {
        badge.monitor_id: badge
        for badge in await session.scalars(
            select(Badge).where(
                Badge.workspace_id.in_(workspace_ids),
                Badge.kind == BadgeKind.MONITOR.value,
                Badge.monitor_id.in_(monitor_ids),
            )
        )
        if badge.monitor_id is not None
    }
    tags = {tag for monitor in monitors for tag in monitor.tags}
    tag_badges: dict[tuple[uuid.UUID, str], Badge] = {}
    if tags:
        rows = await session.scalars(
            select(Badge).where(
                Badge.workspace_id.in_(workspace_ids),
                Badge.kind == BadgeKind.TAG.value,
                Badge.tag.in_(tags),
            )
        )
        for badge in rows:
            if badge.tag is not None:
                tag_badges[(badge.workspace_id, badge.tag)] = badge

    links: dict[uuid.UUID, MonitorBadgeLink] = {}
    for monitor in monitors:
        badge = monitor_badges.get(monitor.id)
        if badge is None:
            raise RuntimeError("Monitor badge is missing")
        tag_links: list[TagBadgeLink] = []
        for tag in monitor.tags:
            tag_badge = tag_badges.get((monitor.workspace_id, tag))
            if tag_badge is None:
                raise RuntimeError("Tag badge is missing")
            tag_links.append(TagBadgeLink(tag=tag, token=tag_badge.token))
        links[monitor.id] = MonitorBadgeLink(token=badge.token, tag_badges=tuple(tag_links))
    return links


async def tokens_for_projects(
    session: AsyncSession,
    projects: Sequence[Project],
) -> dict[uuid.UUID, str]:
    """Project id to badge token. A missing row is a broken invariant."""
    if not projects:
        return {}
    rows = await session.scalars(
        select(Badge).where(
            Badge.workspace_id.in_({project.workspace_id for project in projects}),
            Badge.kind == BadgeKind.PROJECT.value,
            Badge.project_id.in_([project.id for project in projects]),
        )
    )
    tokens = {
        badge.project_id: badge.token for badge in rows if badge.project_id is not None
    }
    if any(project.id not in tokens for project in projects):
        raise RuntimeError("Project badge is missing")
    return tokens


async def _monitor_view(session: AsyncSession, badge: Badge) -> BadgeView:
    if badge.monitor_id is None:
        raise BadgeNotFound
    monitor = await session.scalar(
        select(Monitor).where(
            Monitor.id == badge.monitor_id,
            Monitor.workspace_id == badge.workspace_id,
        )
    )
    if monitor is None:
        raise BadgeNotFound
    status = STATUS_DOWN if monitor.status == MonitorStatus.DOWN.value else STATUS_UP
    return BadgeView(label=monitor.name, status=status)


async def _project_view(session: AsyncSession, badge: Badge) -> BadgeView:
    if badge.project_id is None:
        raise BadgeNotFound
    project = await session.scalar(
        select(Project).where(
            Project.id == badge.project_id,
            Project.workspace_id == badge.workspace_id,
        )
    )
    if project is None:
        raise BadgeNotFound
    status = await _aggregate_status(
        session,
        Monitor.workspace_id == badge.workspace_id,
        Monitor.project_id == badge.project_id,
    )
    return BadgeView(label=project.name, status=status)


async def _tag_view(session: AsyncSession, badge: Badge) -> BadgeView:
    if not badge.tag:
        raise BadgeNotFound
    status = await _aggregate_status(
        session,
        Monitor.workspace_id == badge.workspace_id,
        literal(badge.tag) == any_(Monitor.tags),
    )
    return BadgeView(label=badge.tag, status=status)


async def _aggregate_status(session: AsyncSession, *criteria: object) -> str:
    total, down = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(Monitor.status == MonitorStatus.DOWN.value),
            ).where(*criteria)
        )
    ).one()
    if int(total) == 0:
        return STATUS_NONE
    if int(down) > 0:
        return STATUS_DOWN
    return STATUS_UP


async def _insert_badge(session: AsyncSession, badge: Badge) -> Badge:
    last_error: IntegrityError | None = None
    for attempt in range(_TOKEN_ATTEMPTS):
        if attempt:
            badge.token = _new_token()
        try:
            async with session.begin_nested():
                session.add(badge)
                await session.flush()
            return badge
        except IntegrityError as exc:
            if badge in session:
                session.expunge(badge)
            last_error = exc
            name = _constraint_name(exc)
            if name in _OWNER_UNIQUES:
                found = await _existing_badge(session, badge)
                if found is not None:
                    return found
                raise
            if name != _TOKEN_UNIQUE or attempt == _TOKEN_ATTEMPTS - 1:
                raise
    if last_error is not None:
        raise last_error
    raise RuntimeError("Badge insert did not complete")


async def _existing_badge(session: AsyncSession, badge: Badge) -> Badge | None:
    if badge.kind == BadgeKind.MONITOR.value and badge.monitor_id is not None:
        return await session.scalar(
            select(Badge).where(
                Badge.workspace_id == badge.workspace_id,
                Badge.monitor_id == badge.monitor_id,
            )
        )
    if badge.kind == BadgeKind.PROJECT.value and badge.project_id is not None:
        return await session.scalar(
            select(Badge).where(
                Badge.workspace_id == badge.workspace_id,
                Badge.project_id == badge.project_id,
            )
        )
    if badge.kind == BadgeKind.TAG.value and badge.tag is not None:
        return await session.scalar(
            select(Badge).where(
                Badge.workspace_id == badge.workspace_id,
                Badge.tag == badge.tag,
            )
        )
    return None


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
    for name in (_TOKEN_UNIQUE, *_OWNER_UNIQUES):
        if name in text:
            return name
    return None
