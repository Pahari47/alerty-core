"""add discord installs

Records a Discord server a workspace connected. It is not a send target.
Existing rows are not backfilled. Downgrade drops the table. Those installs
are not restored.

Revision ID: b3e7c1a94d26
Revises: a9e4c1b72d58
Create Date: 2026-11-20 17:40:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "b3e7c1a94d26"
down_revision: str | Sequence[str] | None = "a9e4c1b72d58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "discord_installs",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("guild_id", sa.Text(), nullable=False),
        sa.Column("guild_name", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "guild_id ~ '^[0-9]{17,20}$'",
            name=op.f("ck_discord_installs_guild_id_snowflake"),
        ),
        sa.CheckConstraint(
            "guild_name = btrim(guild_name) AND char_length(guild_name) BETWEEN 1 AND 100",
            name=op.f("ck_discord_installs_guild_name_length"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_discord_installs_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_discord_installs")),
        sa.UniqueConstraint(
            "workspace_id",
            "guild_id",
            name="uq_discord_installs_workspace_id_guild_id",
        ),
    )
    op.create_index(
        op.f("ix_discord_installs_workspace_id"),
        "discord_installs",
        ["workspace_id"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_discord_installs_workspace_id"), table_name="discord_installs")
    op.drop_table("discord_installs")
