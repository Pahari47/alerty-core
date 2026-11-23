"""set monitors.only_post default to true

New rows default to true. SET DEFAULT does not rewrite existing rows, so a
monitor that is already false stays false. There is no backfill.

Downgrade sets the default back to false and also does not rewrite rows.
A stored true stays true.

Revision ID: c5e8a2b91d47
Revises: d4a8f1c72e95
Create Date: 2026-11-23 13:40:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "c5e8a2b91d47"
down_revision: str | Sequence[str] | None = "d4a8f1c72e95"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.alter_column(
        "monitors",
        "only_post",
        server_default=sa.text("true"),
        existing_type=sa.Boolean(),
        existing_nullable=False,
        existing_server_default=sa.text("false"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.alter_column(
        "monitors",
        "only_post",
        server_default=sa.text("false"),
        existing_type=sa.Boolean(),
        existing_nullable=False,
        existing_server_default=sa.text("true"),
    )
