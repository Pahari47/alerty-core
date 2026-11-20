"""A Discord server a workspace connected. Not a send target."""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from alertify.db.base import Base, created_at_column, updated_at_column, uuid_pk, workspace_fk


class DiscordInstall(Base):
    """One Discord guild this workspace's bot install can see.

    ``guild_id`` is the Discord snowflake. ``guild_name`` is the name Discord
    returned, trimmed and at most 100 characters. Connecting the same guild
    again updates the name. Deleting the workspace deletes the row.
    """

    __tablename__ = "discord_installs"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "guild_id",
            name="uq_discord_installs_workspace_id_guild_id",
        ),
        CheckConstraint(
            "guild_id ~ '^[0-9]{17,20}$'",
            name="guild_id_snowflake",
        ),
        CheckConstraint(
            "guild_name = btrim(guild_name) AND char_length(guild_name) BETWEEN 1 AND 100",
            name="guild_name_length",
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    guild_id: Mapped[str] = mapped_column(Text, nullable=False)
    guild_name: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
