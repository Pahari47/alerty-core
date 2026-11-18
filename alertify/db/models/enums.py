"""String values stored in the database. Postgres enums are intentionally not used."""

from enum import StrEnum

from sqlalchemy import CheckConstraint, TextClause, text


class MemberRole(StrEnum):
    OWNER = "owner"
    MEMBER = "member"


class ApiKeyAccess(StrEnum):
    READ = "read"
    WRITE = "write"


class ReportCadence(StrEnum):
    OFF = "off"
    WEEKLY = "weekly"
    MONTHLY = "monthly"


class ReminderCadence(StrEnum):
    OFF = "off"
    HOURLY = "hourly"
    DAILY = "daily"


class CheckType(StrEnum):
    HEARTBEAT = "heartbeat"


class ScheduleType(StrEnum):
    INTERVAL = "interval"
    CRON = "cron"


class MonitorStatus(StrEnum):
    NEW = "new"
    UP = "up"
    DOWN = "down"
    PAUSED = "paused"


class BadgeKind(StrEnum):
    MONITOR = "monitor"
    PROJECT = "project"
    TAG = "tag"


class PingKind(StrEnum):
    SUCCESS = "success"
    START = "start"
    FAIL = "fail"
    LOG = "log"
    IGNORED = "ignored"


class KeywordNoMatch(StrEnum):
    FAILURE = "failure"
    IGNORE = "ignore"


class ChannelType(StrEnum):
    EMAIL = "email"
    SLACK = "slack"
    TELEGRAM = "telegram"
    WEBHOOK = "webhook"
    DISCORD = "discord"
    NTFY = "ntfy"
    PAGERDUTY = "pagerduty"
    MSTEAMS = "msteams"
    APPRISE = "apprise"


class AlertMode(StrEnum):
    DOWN_AND_RECOVERY = "down_and_recovery"
    DOWN_ONLY = "down_only"


class EventType(StrEnum):
    PING_RECEIVED = "ping.received"
    MONITOR_DOWN = "monitor.down"
    MONITOR_RECOVERED = "monitor.recovered"
    MONITOR_PAUSED = "monitor.paused"
    MONITOR_RESUMED = "monitor.resumed"


class NotificationStatus(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"


class NotificationAttemptStatus(StrEnum):
    SENT = "sent"
    FAILED = "failed"


def sql_string(value: str) -> TextClause:
    """Quote a trusted constant for use as a server default."""
    if not value.isascii() or "'" in value or "\\" in value:
        raise ValueError(f"unsafe SQL string default: {value!r}")
    return text(f"'{value}'")


def values_in(column: str, enum_cls: type[StrEnum], name: str) -> CheckConstraint:
    allowed = ", ".join(f"'{member.value}'" for member in enum_cls)
    return CheckConstraint(f"{column} IN ({allowed})", name=name)


def not_blank(column: str, name: str) -> CheckConstraint:
    return CheckConstraint(
        f"{column} = btrim({column}) AND char_length({column}) > 0",
        name=name,
    )


def null_or_not_blank(column: str, name: str) -> CheckConstraint:
    """Null is allowed. A present value must be trimmed and non-empty."""
    return CheckConstraint(
        f"{column} IS NULL OR ({column} = btrim({column}) AND char_length({column}) > 0)",
        name=name,
    )
