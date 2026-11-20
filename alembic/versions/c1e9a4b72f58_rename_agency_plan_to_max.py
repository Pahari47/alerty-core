"""rename the agency plan display name to MAX

The plan code stays agency. Existing monitors stay. Downgrade restores
the display name Agency and does not touch monitors or plan codes.

Revision ID: c1e9a4b72f58
Revises: e2b7c4a91d58
Create Date: 2026-11-21 01:15:00.000000

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1e9a4b72f58"
down_revision: str | Sequence[str] | None = "e2b7c4a91d58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(
        "UPDATE plans SET name = 'MAX', updated_at = now() WHERE code = 'agency'"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(
        "UPDATE plans SET name = 'Agency', updated_at = now() WHERE code = 'agency'"
    )
