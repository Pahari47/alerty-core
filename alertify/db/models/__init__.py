"""All tables. Importing this package registers them on ``Base.metadata``."""

from alertify.db.models.billing import BillingEvent, Subscription
from alertify.db.models.delivery import Channel, Event, Notification, NotificationAttempt
from alertify.db.models.discord import DiscordInstall
from alertify.db.models.feedback import Feedback
from alertify.db.models.slack import SlackInstall
from alertify.db.models.plan import Plan
from alertify.db.models.enums import (
    AlertMode,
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
from alertify.db.models.identity import ApiKey, PasswordResetNonce, User, Workspace, WorkspaceMember
from alertify.db.models.monitoring import (
    Badge,
    ChannelGroup,
    ChannelGroupChannel,
    Incident,
    Monitor,
    MonitorChannel,
    MonitorChannelGroup,
    Ping,
    Project,
)

__all__ = [
    "AlertMode",
    "ApiKey",
    "ApiKeyAccess",
    "Badge",
    "BadgeKind",
    "BillingEvent",
    "Channel",
    "ChannelGroup",
    "ChannelGroupChannel",
    "ChannelType",
    "CheckType",
    "DiscordInstall",
    "Event",
    "EventType",
    "Feedback",
    "Incident",
    "KeywordNoMatch",
    "MemberRole",
    "Monitor",
    "MonitorChannel",
    "MonitorChannelGroup",
    "MonitorStatus",
    "Notification",
    "NotificationAttempt",
    "NotificationAttemptStatus",
    "NotificationStatus",
    "PasswordResetNonce",
    "Ping",
    "PingKind",
    "Plan",
    "Project",
    "ReminderCadence",
    "ReportCadence",
    "ScheduleType",
    "SlackInstall",
    "Subscription",
    "User",
    "Workspace",
    "WorkspaceMember",
]
