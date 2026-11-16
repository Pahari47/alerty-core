"""add monitors.only_post

Existing monitors stay false, so GET and POST both keep recording. The
server default fills those rows. There is no other backfill.

Downgrade drops the column. A later upgrade sets every monitor back to
false; a stored true is not restored.

Revision ID: b2e6d4a80c19
Revises: f1c8a6e24b70
Create Date: 2026-11-16 20:40:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'b2e6d4a80c19'
down_revision: str | Sequence[str] | None = 'f1c8a6e24b70'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'monitors',
        sa.Column(
            'only_post',
            sa.Boolean(),
            server_default=sa.text('false'),
            nullable=False,
            comment='When true, only POST records a ping. GET and HEAD do not.',
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('monitors', 'only_post')
