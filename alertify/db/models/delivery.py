"""Channels, domain events, and notification deliveries."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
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
    AlertMode,
    ChannelType,
    EventType,
    NotificationAttemptStatus,
    NotificationStatus,
    not_blank,
    sql_string,
    values_in,
)


class Channel(Base):
    """A notification target owned by a workspace. ``config`` is channel-specific."""

    __tablename__ = "channels"
    __table_args__ = (
        not_blank("name", "name_not_blank"),
        values_in("type", ChannelType, "type"),
        values_in("alert_mode", AlertMode, "alert_mode"),
        CheckConstraint("jsonb_typeof(config) = 'object'", name="config_object"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("true"),
    )
    alert_mode: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=AlertMode.DOWN_AND_RECOVERY.value,
        server_default=sql_string(AlertMode.DOWN_AND_RECOVERY.value),
        comment="down_and_recovery or down_only. Existing channels stay down_and_recovery.",
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class Event(Base):
    """Something that happened to a monitor.

    Notifications, audit, and later analytics read these rows. They are not
    written from inside a notification send.
    """

    __tablename__ = "events"
    __table_args__ = (
        values_in("type", EventType, "type"),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="payload_object"),
        Index(
            "ix_events_unprocessed",
            "created_at",
            postgresql_where=text("processed_at IS NULL"),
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
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="Set when the forwarder has finished with this event.",
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class Notification(Base):
    """Delivery of one event through one channel.

    The unique pair stops a retried forwarder pass from inserting a second row.
    """

    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint(
            "event_id",
            "channel_id",
            name="uq_notifications_event_id_channel_id",
        ),
        values_in("status", NotificationStatus, "status"),
        CheckConstraint("attempt_count >= 0", name="attempt_count_non_negative"),
        Index(
            "ix_notifications_due",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    event_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("events.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("channels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        server_default=sql_string(NotificationStatus.PENDING.value),
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    last_error: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="A pending row is due when this is null or no later than now.",
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class NotificationAttempt(Base):
    """One finished try to deliver a notification. There is no started row."""

    __tablename__ = "notification_attempts"
    __table_args__ = (
        UniqueConstraint(
            "notification_id",
            "attempt_number",
            name="uq_notification_attempts_notification_id_attempt_number",
        ),
        values_in("status", NotificationAttemptStatus, "status"),
        CheckConstraint("attempt_number >= 1", name="attempt_number_at_least_one"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    notification_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("notifications.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
