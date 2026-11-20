"""add slack installs

Records one Slack channel a workspace connected. It is not a send target.
Existing channel rows are not changed. Downgrade drops the table. Those
installs are not restored.

Revision ID: c7a2e9d14f63
Revises: b3e7c1a94d26
Create Date: 2026-11-20 18:50:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "c7a2e9d14f63"
down_revision: str | Sequence[str] | None = "b3e7c1a94d26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "slack_installs",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("team_id", sa.Text(), nullable=False),
        sa.Column("team_name", sa.Text(), nullable=False),
        sa.Column("channel_id", sa.Text(), nullable=False),
        sa.Column("channel_name", sa.Text(), nullable=False),
        sa.Column(
            "webhook_url",
            sa.Text(),
            nullable=False,
            comment="Slack incoming webhook. Never logged.",
        ),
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
            "team_id = btrim(team_id) AND char_length(team_id) BETWEEN 1 AND 32",
            name=op.f("ck_slack_installs_team_id_trimmed"),
        ),
        sa.CheckConstraint(
            "channel_id = btrim(channel_id) AND char_length(channel_id) BETWEEN 1 AND 32",
            name=op.f("ck_slack_installs_channel_id_trimmed"),
        ),
        sa.CheckConstraint(
            "team_name = btrim(team_name) AND char_length(team_name) BETWEEN 1 AND 255",
            name=op.f("ck_slack_installs_team_name_trimmed"),
        ),
        sa.CheckConstraint(
            "channel_name = btrim(channel_name) "
            "AND char_length(channel_name) BETWEEN 1 AND 80 "
            "AND left(channel_name, 1) <> '#'",
            name=op.f("ck_slack_installs_channel_name_trimmed"),
        ),
        sa.CheckConstraint(
            "webhook_url = btrim(webhook_url) "
            "AND lower(left(webhook_url, 8)) = 'https://' "
            "AND char_length(webhook_url) > 8 "
            "AND substring(webhook_url from 9 for 1) NOT IN ('/', '?', '#')",
            name=op.f("ck_slack_installs_webhook_url_https"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_slack_installs_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_slack_installs")),
        sa.UniqueConstraint(
            "workspace_id",
            "team_id",
            "channel_id",
            name="uq_slack_installs_workspace_id_team_id_channel_id",
        ),
    )
    op.create_index(
        op.f("ix_slack_installs_workspace_id"),
        "slack_installs",
        ["workspace_id"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_slack_installs_workspace_id"), table_name="slack_installs")
    op.drop_table("slack_installs")
