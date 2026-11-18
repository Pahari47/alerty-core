"""add channel groups

A group is a named bundle of channels in one workspace. It is not a send
target. Existing monitors gain no rows, so a monitor whose set was never
replaced still alerts every enabled channel.

Downgrade drops the three tables. Group memberships and monitor attachments
are not restored.

Revision ID: c2d8a4e91b70
Revises: b7e1a4c90f28
Create Date: 2026-11-18 18:10:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "c2d8a4e91b70"
down_revision: str | Sequence[str] | None = "b7e1a4c90f28"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "channel_groups",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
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
            "name = btrim(name) AND char_length(name) > 0",
            name=op.f("ck_channel_groups_name_not_blank"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_channel_groups_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_channel_groups")),
        sa.UniqueConstraint(
            "workspace_id",
            "name",
            name="uq_channel_groups_workspace_id_name",
        ),
    )
    op.create_index(
        op.f("ix_channel_groups_workspace_id"),
        "channel_groups",
        ["workspace_id"],
        unique=False,
    )
    op.create_table(
        "channel_group_channels",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("group_id", sa.UUID(), nullable=False),
        sa.Column("channel_id", sa.UUID(), nullable=False),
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
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_channel_group_channels_channel_id_channels"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["channel_groups.id"],
            name=op.f("fk_channel_group_channels_group_id_channel_groups"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_channel_group_channels_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_channel_group_channels")),
        sa.UniqueConstraint(
            "group_id",
            "channel_id",
            name="uq_channel_group_channels_group_id_channel_id",
        ),
    )
    op.create_index(
        op.f("ix_channel_group_channels_channel_id"),
        "channel_group_channels",
        ["channel_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_channel_group_channels_workspace_id"),
        "channel_group_channels",
        ["workspace_id"],
        unique=False,
    )
    op.create_table(
        "monitor_channel_groups",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("monitor_id", sa.UUID(), nullable=False),
        sa.Column("group_id", sa.UUID(), nullable=False),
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
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["channel_groups.id"],
            name=op.f("fk_monitor_channel_groups_group_id_channel_groups"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["monitor_id"],
            ["monitors.id"],
            name=op.f("fk_monitor_channel_groups_monitor_id_monitors"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_monitor_channel_groups_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_monitor_channel_groups")),
        sa.UniqueConstraint(
            "monitor_id",
            "group_id",
            name="uq_monitor_channel_groups_monitor_id_group_id",
        ),
    )
    op.create_index(
        op.f("ix_monitor_channel_groups_group_id"),
        "monitor_channel_groups",
        ["group_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_monitor_channel_groups_workspace_id"),
        "monitor_channel_groups",
        ["workspace_id"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        op.f("ix_monitor_channel_groups_workspace_id"),
        table_name="monitor_channel_groups",
    )
    op.drop_index(
        op.f("ix_monitor_channel_groups_group_id"),
        table_name="monitor_channel_groups",
    )
    op.drop_table("monitor_channel_groups")
    op.drop_index(
        op.f("ix_channel_group_channels_workspace_id"),
        table_name="channel_group_channels",
    )
    op.drop_index(
        op.f("ix_channel_group_channels_channel_id"),
        table_name="channel_group_channels",
    )
    op.drop_table("channel_group_channels")
    op.drop_index(op.f("ix_channel_groups_workspace_id"), table_name="channel_groups")
    op.drop_table("channel_groups")
