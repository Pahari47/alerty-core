"""add api_keys.access

Existing keys stay write. The column is non-null and defaults to write.
There is no other backfill.

Downgrade drops the column. A later upgrade sets every key back to write;
a stored read access is not restored.

Revision ID: f6a2c8d14e37
Revises: d5b8e2a41c70
Create Date: 2026-11-18 15:40:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "f6a2c8d14e37"
down_revision: str | Sequence[str] | None = "d5b8e2a41c70"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "api_keys",
        sa.Column(
            "access",
            sa.String(length=16),
            server_default=sa.text("'write'"),
            nullable=False,
            comment="read or write. Existing keys stay write.",
        ),
    )
    op.create_check_constraint(
        op.f("ck_api_keys_access"),
        "api_keys",
        "access IN ('read', 'write')",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f("ck_api_keys_access"), "api_keys", type_="check")
    op.drop_column("api_keys", "access")
