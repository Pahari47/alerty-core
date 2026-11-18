"""All tables. Importing this package registers them on ``Base.metadata``."""

from alertify.db.models.delivery import Channel, Event, Notification, NotificationAttempt
from alertify.db.models.plan import Plan
from alertify.db.models.enums import (
    ApiKeyAccess,
    BadgeKind,
    ChannelType,
    CheckType,
    EventType,
    KeywordNoMatch,
    MemberRole,
    MonitorStatus,
    NotificationAttemptStatus,
    NotificationStatus,
    PingKind,
    ReminderCadence,
    ReportCadence,
    ScheduleType,
)
from alertify.db.models.identity import ApiKey, User, Workspace, WorkspaceMember
from alertify.db.models.monitoring import Badge, Incident, Monitor, MonitorChannel, Ping, Project

__all__ = [
    "ApiKey",
    "ApiKeyAccess",
    "Badge",
    "BadgeKind",
    "Channel",
    "ChannelType",
    "CheckType",
    "Event",
    "EventType",
    "Incident",
    "KeywordNoMatch",
    "MemberRole",
    "Monitor",
    "MonitorChannel",
    "MonitorStatus",
    "Notification",
    "NotificationAttempt",
    "NotificationAttemptStatus",
    "NotificationStatus",
    "Ping",
    "PingKind",
    "Plan",
    "Project",
    "ReminderCadence",
    "ReportCadence",
    "ScheduleType",
    "User",
    "Workspace",
    "WorkspaceMember",
]
