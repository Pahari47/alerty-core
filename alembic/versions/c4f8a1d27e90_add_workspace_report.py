"""add workspace email report columns

Existing workspaces stay off. report_enabled_at and report_sent_period
stay null. There is no other backfill.

Downgrade drops the three columns. A later upgrade sets every workspace
back to off; a stored cadence is not restored.

Revision ID: c4f8a1d27e90
Revises: b2e6d4a80c19
Create Date: 2026-11-16 21:30:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'c4f8a1d27e90'
down_revision: str | Sequence[str] | None = 'b2e6d4a80c19'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'workspaces',
        sa.Column(
            'report',
            sa.String(length=16),
            server_default=sa.text("'off'"),
            nullable=False,
            comment='Email report cadence: off, weekly, or monthly.',
        ),
    )
    op.add_column(
        'workspaces',
        sa.Column(
            'report_enabled_at',
            sa.DateTime(timezone=True),
            nullable=True,
            comment='Set when the report changes to weekly or monthly.',
        ),
    )
    op.add_column(
        'workspaces',
        sa.Column(
            'report_sent_period',
            sa.String(length=32),
            nullable=True,
            comment='Period key of the last report email that was sent.',
        ),
    )
    op.create_check_constraint(
        op.f('ck_workspaces_report'),
        'workspaces',
        "report IN ('off', 'weekly', 'monthly')",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f('ck_workspaces_report'), 'workspaces', type_='check')
    op.drop_column('workspaces', 'report_sent_period')
    op.drop_column('workspaces', 'report_enabled_at')
    op.drop_column('workspaces', 'report')
