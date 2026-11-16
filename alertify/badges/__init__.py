"""Public status badges for a monitor, a project, or a tag."""

from alertify.badges.errors import BadgeNotFound
from alertify.badges.service import (
    BadgeView,
    MonitorBadgeLink,
    TagBadgeLink,
    ensure_monitor_badge,
    ensure_project_badge,
    ensure_tag_badges,
    links_for_monitors,
    resolve_badge,
    tokens_for_projects,
)

__all__ = [
    "BadgeNotFound",
    "BadgeView",
    "MonitorBadgeLink",
    "TagBadgeLink",
    "ensure_monitor_badge",
    "ensure_project_badge",
    "ensure_tag_badges",
    "links_for_monitors",
    "resolve_badge",
    "tokens_for_projects",
]
