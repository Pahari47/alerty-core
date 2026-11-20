"""A Slack channel a workspace connected. Not a send target."""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from alertify.db.base import Base, created_at_column, updated_at_column, uuid_pk, workspace_fk

_TEAM_ID = "team_id = btrim(team_id) AND char_length(team_id) BETWEEN 1 AND 32"
_CHANNEL_ID = "channel_id = btrim(channel_id) AND char_length(channel_id) BETWEEN 1 AND 32"
_TEAM_NAME = "team_name = btrim(team_name) AND char_length(team_name) BETWEEN 1 AND 255"
_CHANNEL_NAME = (
    "channel_name = btrim(channel_name) "
    "AND char_length(channel_name) BETWEEN 1 AND 80 "
    "AND left(channel_name, 1) <> '#'"
)
_WEBHOOK_URL = (
    "webhook_url = btrim(webhook_url) "
    "AND lower(left(webhook_url, 8)) = 'https://' "
    "AND char_length(webhook_url) > 8 "
    "AND substring(webhook_url from 9 for 1) NOT IN ('/', '?', '#')"
)


class SlackInstall(Base):
    """One Slack incoming webhook this workspace connected.

    ``team_id`` and ``channel_id`` are Slack's ids. ``channel_name`` has no
    leading ``#``. ``webhook_url`` is https and is never logged. Connecting
    the same channel again updates the names and the webhook. Deleting the
    workspace deletes the row.
    """

    __tablename__ = "slack_installs"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "team_id",
            "channel_id",
            name="uq_slack_installs_workspace_id_team_id_channel_id",
        ),
        CheckConstraint(_TEAM_ID, name="team_id_trimmed"),
        CheckConstraint(_CHANNEL_ID, name="channel_id_trimmed"),
        CheckConstraint(_TEAM_NAME, name="team_name_trimmed"),
        CheckConstraint(_CHANNEL_NAME, name="channel_name_trimmed"),
        CheckConstraint(_WEBHOOK_URL, name="webhook_url_https"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    team_id: Mapped[str] = mapped_column(Text, nullable=False)
    team_name: Mapped[str] = mapped_column(Text, nullable=False)
    channel_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_name: Mapped[str] = mapped_column(Text, nullable=False)
    webhook_url: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="Slack incoming webhook. Never logged.",
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    def __repr__(self) -> str:
        return (
            "SlackInstall("
            f"id={self.id!s}, workspace_id={self.workspace_id!s}, "
            f"team_id={self.team_id!r}, team_name={self.team_name!r}, "
            f"channel_id={self.channel_id!r}, channel_name={self.channel_name!r})"
        )
