"""add pings.exit_code

Existing ping rows stay null. There is no backfill and no server default.
The check allows null or an integer from 0 through 255.

Downgrade drops the check and the column. Stored exit codes are not restored.

Revision ID: f1c8a6e24b70
Revises: d8a4f2c19e63
Create Date: 2026-11-16 19:45:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'f1c8a6e24b70'
down_revision: str | Sequence[str] | None = 'd8a4f2c19e63'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('pings', sa.Column('exit_code', sa.SmallInteger(), nullable=True))
    op.create_check_constraint(
        op.f('ck_pings_exit_code_range'),
        'pings',
        'exit_code IS NULL OR (exit_code >= 0 AND exit_code <= 255)',
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f('ck_pings_exit_code_range'), 'pings', type_='check')
    op.drop_column('pings', 'exit_code')
