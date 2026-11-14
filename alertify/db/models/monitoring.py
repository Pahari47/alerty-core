"""Projects, heartbeat monitors, pings, and incidents."""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from alertify.db.base import (
    Base,
    created_at_column,
    updated_at_column,
    uuid_pk,
    workspace_fk,
)
from alertify.db.models.enums import CheckType, MonitorStatus, not_blank, sql_string, values_in

_DUE_STATUSES = ", ".join(
    f"'{status.value}'" for status in (MonitorStatus.NEW, MonitorStatus.UP)
)


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (not_blank("name", "name_not_blank"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class Monitor(Base):
    """A heartbeat check.

    ``next_expected_at`` is the deadline the worker compares with ``now()``.
    ``ix_monitors_due`` indexes that column for rows still eligible to go down
    (``new`` and ``up``). Paused and down rows stay out of the index.
    """

    __tablename__ = "monitors"
    __table_args__ = (
        not_blank("name", "name_not_blank"),
        values_in("check_type", CheckType, "check_type"),
        values_in("status", MonitorStatus, "status"),
        CheckConstraint("interval_seconds > 0", name="interval_seconds_positive"),
        CheckConstraint(
            "grace_period_seconds >= 0",
            name="grace_period_seconds_non_negative",
        ),
        CheckConstraint(
            "ping_token = btrim(ping_token) AND char_length(ping_token) >= 32",
            name="ping_token_secret",
        ),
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
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    grace_period_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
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


class Ping(Base):
    """Append-only record of one received heartbeat."""

    __tablename__ = "pings"
    __table_args__ = (
        Index("ix_pings_monitor_id_received_at", "monitor_id", "received_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    monitor_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("monitors.id", ondelete="CASCADE"),
        nullable=False,
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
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
