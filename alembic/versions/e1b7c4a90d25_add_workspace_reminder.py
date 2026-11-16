"""add workspace down reminder columns

Existing workspaces stay off. reminder_enabled_at and reminder_sent_at
stay null. There is no other backfill.

Downgrade drops the three columns. A later upgrade sets every workspace
back to off; a stored cadence and the sent timestamp are not restored.

Revision ID: e1b7c4a90d25
Revises: c4f8a1d27e90
Create Date: 2026-11-16 22:10:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'e1b7c4a90d25'
down_revision: str | Sequence[str] | None = 'c4f8a1d27e90'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'workspaces',
        sa.Column(
            'reminder',
            sa.String(length=16),
            server_default=sa.text("'off'"),
            nullable=False,
            comment='Down reminder cadence: off, hourly, or daily.',
        ),
    )
    op.add_column(
        'workspaces',
        sa.Column(
            'reminder_enabled_at',
            sa.DateTime(timezone=True),
            nullable=True,
            comment='Set when the reminder changes to hourly or daily.',
        ),
    )
    op.add_column(
        'workspaces',
        sa.Column(
            'reminder_sent_at',
            sa.DateTime(timezone=True),
            nullable=True,
            comment='When the last down reminder email was sent.',
        ),
    )
    op.create_check_constraint(
        op.f('ck_workspaces_reminder'),
        'workspaces',
        "reminder IN ('off', 'hourly', 'daily')",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f('ck_workspaces_reminder'), 'workspaces', type_='check')
    op.drop_column('workspaces', 'reminder_sent_at')
    op.drop_column('workspaces', 'reminder_enabled_at')
    op.drop_column('workspaces', 'reminder')
