"""add feedback

Stores one dashboard message for a workspace user. Existing rows are not
backfilled. Downgrade drops the table. Those messages are not restored.

Revision ID: d4a8f1c72e95
Revises: b8e4c1a72f90
Create Date: 2026-11-22 18:10:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "d4a8f1c72e95"
down_revision: str | Sequence[str] | None = "b8e4c1a72f90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "feedback",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column(
            "message",
            sa.Text(),
            nullable=False,
            comment="Dashboard message. Never logged.",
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
            "message = btrim(message) AND char_length(message) BETWEEN 1 AND 4000",
            name=op.f("ck_feedback_message_trimmed"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_feedback_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_feedback_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_feedback")),
    )
    op.create_index(
        op.f("ix_feedback_workspace_id"),
        "feedback",
        ["workspace_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_feedback_user_id"),
        "feedback",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "ix_feedback_workspace_id_created_at",
        "feedback",
        ["workspace_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_feedback_workspace_id_created_at", table_name="feedback")
    op.drop_index(op.f("ix_feedback_user_id"), table_name="feedback")
    op.drop_index(op.f("ix_feedback_workspace_id"), table_name="feedback")
    op.drop_table("feedback")
