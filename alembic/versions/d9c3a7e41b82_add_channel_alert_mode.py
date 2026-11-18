"""add channels.alert_mode

Existing channels stay down_and_recovery. The column is non-null and the
server default fills rows already in the table. There is no other backfill.

Downgrade drops the column. A later upgrade sets every channel back to
down_and_recovery; a stored down_only mode is not restored.

Revision ID: d9c3a7e41b82
Revises: c2d8a4e91b70
Create Date: 2026-11-18 18:40:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "d9c3a7e41b82"
down_revision: str | Sequence[str] | None = "c2d8a4e91b70"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "channels",
        sa.Column(
            "alert_mode",
            sa.String(length=32),
            server_default=sa.text("'down_and_recovery'"),
            nullable=False,
            comment="down_and_recovery or down_only. Existing channels stay down_and_recovery.",
        ),
    )
    op.create_check_constraint(
        op.f("ck_channels_alert_mode"),
        "channels",
        "alert_mode IN ('down_and_recovery', 'down_only')",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f("ck_channels_alert_mode"), "channels", type_="check")
    op.drop_column("channels", "alert_mode")
