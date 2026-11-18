"""add monitors.description

Existing monitors stay null, so they have no runbook. There is no backfill.

Downgrade drops the column. A stored runbook is not restored.

Revision ID: c9e4b7a21d58
Revises: a7d3e1c84b20
Create Date: 2026-11-18 09:00:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "c9e4b7a21d58"
down_revision: str | Sequence[str] | None = "a7d3e1c84b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "monitors",
        sa.Column(
            "description",
            sa.Text(),
            nullable=True,
            comment="Optional runbook. Null when there is none.",
        ),
    )
    op.create_check_constraint(
        op.f("ck_monitors_description_text"),
        "monitors",
        "description IS NULL OR ("
        "description = btrim(description) "
        "AND char_length(description) > 0 "
        "AND char_length(description) <= 2000)",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f("ck_monitors_description_text"), "monitors", type_="check")
    op.drop_column("monitors", "description")
