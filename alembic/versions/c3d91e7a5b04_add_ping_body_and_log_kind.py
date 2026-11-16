"""add pings.body and allow kind log

Existing ping rows get a null body. There is no server default.
The kind check is replaced so ``log`` is allowed.

Downgrade deletes log pings so the previous kind check can be restored,
then drops ``body``. Those rows and any stored body text are not restored.

Revision ID: c3d91e7a5b04
Revises: b6c2e9a41d80
Create Date: 2026-11-16 18:00:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'c3d91e7a5b04'
down_revision: str | Sequence[str] | None = 'b6c2e9a41d80'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('pings', sa.Column('body', sa.Text(), nullable=True))
    op.drop_constraint(op.f('ck_pings_kind'), 'pings', type_='check')
    op.create_check_constraint(
        op.f('ck_pings_kind'),
        'pings',
        "kind IN ('success', 'start', 'fail', 'log')",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DELETE FROM pings WHERE kind = 'log'")
    op.drop_constraint(op.f('ck_pings_kind'), 'pings', type_='check')
    op.create_check_constraint(
        op.f('ck_pings_kind'),
        'pings',
        "kind IN ('success', 'start', 'fail')",
    )
    op.drop_column('pings', 'body')
