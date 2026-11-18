"""Projects, heartbeat monitors, badges, pings, and incidents."""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from alertify.db.base import (
    Base,
    created_at_column,
    updated_at_column,
    uuid_pk,
    workspace_fk,
)
from alertify.db.models.enums import (
    BadgeKind,
    CheckType,
    KeywordNoMatch,
    MonitorStatus,
    PingKind,
    ScheduleType,
    not_blank,
    sql_string,
    values_in,
)

_DUE_STATUSES = ", ".join(
    f"'{status.value}'" for status in (MonitorStatus.NEW, MonitorStatus.UP)
)

# One owner column, matching kind. The other two stay null.
_BADGE_SHAPE = (
    "(kind = 'monitor' AND monitor_id IS NOT NULL AND project_id IS NULL AND tag IS NULL) "
    "OR (kind = 'project' AND project_id IS NOT NULL AND monitor_id IS NULL AND tag IS NULL) "
    "OR (kind = 'tag' AND monitor_id IS NULL AND project_id IS NULL "
    "AND tag IS NOT NULL AND tag = btrim(tag) AND char_length(tag) > 0)"
)

# One shape: a fixed interval, or a cron expression in an IANA timezone.
_SCHEDULE_SHAPE = (
    "(schedule_type = 'interval' AND interval_seconds IS NOT NULL "
    "AND interval_seconds >= 60 AND interval_seconds <= 2592000 "
    "AND cron_expression IS NULL AND timezone IS NULL) "
    "OR (schedule_type = 'cron' AND interval_seconds IS NULL "
    "AND cron_expression IS NOT NULL "
    "AND cron_expression = btrim(cron_expression) AND char_length(cron_expression) > 0 "
    "AND timezone IS NOT NULL AND timezone = btrim(timezone) AND char_length(timezone) > 0)"
)


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        not_blank("name", "name_not_blank"),
        CheckConstraint(
            "ping_key = btrim(ping_key) AND char_length(ping_key) >= 32",
            name="ping_key_secret",
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    ping_key: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        unique=True,
        comment="Random secret for slug ping URLs. Not a monitor ping token or a badge token.",
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class Monitor(Base):
    """A heartbeat check on a fixed interval or a cron schedule.

    ``next_expected_at`` is the deadline the worker compares with ``now()``
    (expected time plus grace). ``ix_monitors_due`` indexes that column for
    rows still eligible to go down (``new`` and ``up``). Paused and down rows
    stay out of the index.
    """

    __tablename__ = "monitors"
    __table_args__ = (
        not_blank("name", "name_not_blank"),
        values_in("check_type", CheckType, "check_type"),
        values_in("status", MonitorStatus, "status"),
        values_in("schedule_type", ScheduleType, "schedule_type"),
        CheckConstraint(
            "grace_period_seconds >= 0 AND grace_period_seconds <= 604800",
            name="grace_period_seconds_bounds",
        ),
        CheckConstraint(_SCHEDULE_SHAPE, name="schedule_shape"),
        CheckConstraint("cardinality(tags) <= 10", name="tags_count"),
        CheckConstraint(
            "ping_token = btrim(ping_token) AND char_length(ping_token) >= 32",
            name="ping_token_secret",
        ),
        CheckConstraint(
            "description IS NULL OR ("
            "description = btrim(description) "
            "AND char_length(description) > 0 "
            "AND char_length(description) <= 2000)",
            name="description_text",
        ),
        CheckConstraint(
            "slug IS NULL OR ("
            "project_id IS NOT NULL "
            "AND slug ~ '^[a-z0-9_-]+$' "
            "AND char_length(slug) <= 100)",
            name="slug_shape",
        ),
        CheckConstraint(
            "char_length(failure_keywords) <= 2000 "
            "AND char_length(success_keywords) <= 2000 "
            "AND char_length(start_keywords) <= 2000",
            name="keyword_lists",
        ),
        values_in("keyword_no_match", KeywordNoMatch, "keyword_no_match"),
        Index(
            "ix_monitors_due",
            "next_expected_at",
            postgresql_where=text(f"status IN ({_DUE_STATUSES})"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    check_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        server_default=sql_string(CheckType.HEARTBEAT.value),
    )
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        server_default=sql_string(MonitorStatus.NEW.value),
    )
    schedule_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        server_default=sql_string(ScheduleType.INTERVAL.value),
    )
    interval_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cron_expression: Mapped[str | None] = mapped_column(String(200), nullable=True)
    timezone: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        comment="IANA timezone name. Null for an interval schedule.",
    )
    grace_period_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(String(32)),
        nullable=False,
        server_default=text("'{}'"),
    )
    channels_customized: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="False means there is no stored channel set.",
    )
    only_post: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="When true, only POST records a ping. GET and HEAD do not.",
    )
    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Optional runbook. Null when there is none.",
    )
    keyword_filtering: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="When true, a POST of the success URL is classified by keyword lists.",
    )
    failure_keywords: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default=text("''"),
        comment="Comma-separated failure substrings. Empty matches nothing.",
    )
    success_keywords: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default=text("''"),
        comment="Comma-separated success substrings. Empty matches nothing.",
    )
    start_keywords: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default=text("''"),
        comment="Comma-separated start substrings. Empty matches nothing.",
    )
    keyword_no_match: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=KeywordNoMatch.FAILURE.value,
        server_default=sql_string(KeywordNoMatch.FAILURE.value),
        comment="failure or ignore when no keyword list matches a filtered POST.",
    )
    slug: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        comment="Optional name in the project slug ping URL. Null when the monitor has no slug.",
    )
    ping_token: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        unique=True,
        comment="Random secret embedded in the ping URL. Not the monitor id.",
    )
    next_expected_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="Deadline the worker compares to now() when scanning for due monitors.",
    )
    last_ping_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class MonitorChannel(Base):
    """One channel in a monitor's stored set.

    Rows exist only after the set is replaced. Deleting the monitor or the
    channel deletes these rows. An empty set keeps ``channels_customized``
    true and has no rows.
    """

    __tablename__ = "monitor_channels"
    __table_args__ = (
        UniqueConstraint(
            "monitor_id",
            "channel_id",
            name="uq_monitor_channels_monitor_id_channel_id",
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    monitor_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("monitors.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("channels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class ChannelGroup(Base):
    """A named bundle of channels in one workspace. It is not a send target."""

    __tablename__ = "channel_groups"
    __table_args__ = (
        not_blank("name", "name_not_blank"),
        UniqueConstraint(
            "workspace_id",
            "name",
            name="uq_channel_groups_workspace_id_name",
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class ChannelGroupChannel(Base):
    """One channel in a group.

    Deleting the group or the channel deletes this row. A group may have
    no members after an update.
    """

    __tablename__ = "channel_group_channels"
    __table_args__ = (
        UniqueConstraint(
            "group_id",
            "channel_id",
            name="uq_channel_group_channels_group_id_channel_id",
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    group_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("channel_groups.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("channels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class MonitorChannelGroup(Base):
    """A group attached to a monitor.

    Attaching a group does not copy its channels into ``monitor_channels``.
    Deleting the monitor or the group deletes this row.
    """

    __tablename__ = "monitor_channel_groups"
    __table_args__ = (
        UniqueConstraint(
            "monitor_id",
            "group_id",
            name="uq_monitor_channel_groups_monitor_id_group_id",
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    monitor_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("monitors.id", ondelete="CASCADE"),
        nullable=False,
    )
    group_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("channel_groups.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class Ping(Base):
    """Append-only record of one received heartbeat."""

    __tablename__ = "pings"
    __table_args__ = (
        values_in("kind", PingKind, "kind"),
        CheckConstraint(
            "exit_code IS NULL OR (exit_code >= 0 AND exit_code <= 255)",
            name="exit_code_range",
        ),
        Index("ix_pings_monitor_id_received_at", "monitor_id", "received_at"),
        Index("ix_pings_monitor_id_rid_received_at", "monitor_id", "rid", "received_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    monitor_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("monitors.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default=sql_string(PingKind.SUCCESS.value),
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    body: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="POST body kept for this ping. Null when the request had no body.",
    )
    rid: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        nullable=True,
        comment="Optional run id in canonical form. Null when the ping sent none.",
    )
    duration_ms: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
        comment="Whole milliseconds from the paired start. Null when this ping has no pair.",
    )
    exit_code: Mapped[int | None] = mapped_column(
        SmallInteger,
        nullable=True,
        comment="Exit status from /ping/{token}/{code}, 0 through 255. Null for any other ping.",
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class Incident(Base):
    """A monitor's time spent down. At most one row per monitor has no ``resolved_at``."""

    __tablename__ = "incidents"
    __table_args__ = (
        CheckConstraint(
            "resolved_at IS NULL OR resolved_at >= started_at",
            name="resolved_after_start",
        ),
        Index(
            "uq_incidents_one_open",
            "monitor_id",
            unique=True,
            postgresql_where=text("resolved_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    monitor_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("monitors.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class Badge(Base):
    """Public status token for one monitor, one project, or one tag.

    The token is not the monitor id and not the ping token. Deleting a
    monitor or a project deletes its badge. A tag badge stays when no
    monitor still carries that tag.
    """

    __tablename__ = "badges"
    __table_args__ = (
        values_in("kind", BadgeKind, "kind"),
        CheckConstraint(
            "token = btrim(token) AND char_length(token) >= 32",
            name="token_secret",
        ),
        CheckConstraint(_BADGE_SHAPE, name="shape"),
        Index(
            "uq_badges_monitor_id",
            "monitor_id",
            unique=True,
            postgresql_where=text("monitor_id IS NOT NULL"),
        ),
        Index(
            "uq_badges_project_id",
            "project_id",
            unique=True,
            postgresql_where=text("project_id IS NOT NULL"),
        ),
        Index(
            "uq_badges_workspace_id_tag",
            "workspace_id",
            "tag",
            unique=True,
            postgresql_where=text("tag IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    token: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        unique=True,
        comment="Random secret in the badge URL. Not the monitor id and not the ping token.",
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    monitor_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("monitors.id", ondelete="CASCADE"),
        nullable=True,
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=True,
    )
    tag: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
