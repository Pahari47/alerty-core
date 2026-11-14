"""add pings.kind

Existing ping rows become ``success`` through the server default.
Downgrade drops the check and the column.

Revision ID: f3a8c1d94e27
Revises: e4b7c2a91d06
Create Date: 2026-11-14 23:20:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'f3a8c1d94e27'
down_revision: str | Sequence[str] | None = 'e4b7c2a91d06'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'pings',
        sa.Column(
            'kind',
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'success'"),
        ),
    )
    op.create_check_constraint(
        op.f('ck_pings_kind'),
        'pings',
        "kind IN ('success', 'start', 'fail')",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f('ck_pings_kind'), 'pings', type_='check')
    op.drop_column('pings', 'kind')
