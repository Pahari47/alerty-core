"""add pings.rid and pings.duration_ms

Existing ping rows stay null. There is no backfill and no server default.

Downgrade drops the pairing index and both columns. Stored run ids and
durations are not restored.

Revision ID: d8a4f2c19e63
Revises: c3d91e7a5b04
Create Date: 2026-11-16 18:30:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'd8a4f2c19e63'
down_revision: str | Sequence[str] | None = 'c3d91e7a5b04'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('pings', sa.Column('rid', sa.UUID(), nullable=True))
    op.add_column('pings', sa.Column('duration_ms', sa.BigInteger(), nullable=True))
    op.create_index(
        'ix_pings_monitor_id_rid_received_at',
        'pings',
        ['monitor_id', 'rid', 'received_at'],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_pings_monitor_id_rid_received_at', table_name='pings')
    op.drop_column('pings', 'duration_ms')
    op.drop_column('pings', 'rid')
