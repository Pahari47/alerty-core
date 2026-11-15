"""add webhook channels, notification retry, and attempts

Replaces the channels type check so webhook is allowed, adds
notifications.next_attempt_at with a partial due index, and adds
notification_attempts.

Downgrade drops the table, index, and column, then restores the previous
type check. Restoring that check fails if a webhook channel row exists.

Revision ID: a1c7e5b83f40
Revises: f3a8c1d94e27
Create Date: 2026-11-15 13:10:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'a1c7e5b83f40'
down_revision: str | Sequence[str] | None = 'f3a8c1d94e27'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint(op.f('ck_channels_type'), 'channels', type_='check')
    op.create_check_constraint(
        op.f('ck_channels_type'),
        'channels',
        "type IN ('email', 'slack', 'telegram', 'webhook')",
    )
    op.add_column(
        'notifications',
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        'ix_notifications_due',
        'notifications',
        ['next_attempt_at'],
        unique=False,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_table(
        'notification_attempts',
        sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('workspace_id', sa.UUID(), nullable=False),
        sa.Column('notification_id', sa.UUID(), nullable=False),
        sa.Column('attempt_number', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("status IN ('sent', 'failed')", name=op.f('ck_notification_attempts_status')),
        sa.CheckConstraint('attempt_number >= 1', name=op.f('ck_notification_attempts_attempt_number_at_least_one')),
        sa.ForeignKeyConstraint(['notification_id'], ['notifications.id'], name=op.f('fk_notification_attempts_notification_id_notifications'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_notification_attempts_workspace_id_workspaces'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_notification_attempts')),
        sa.UniqueConstraint('notification_id', 'attempt_number', name='uq_notification_attempts_notification_id_attempt_number'),
    )
    op.create_index(op.f('ix_notification_attempts_notification_id'), 'notification_attempts', ['notification_id'], unique=False)
    op.create_index(op.f('ix_notification_attempts_workspace_id'), 'notification_attempts', ['workspace_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_notification_attempts_workspace_id'), table_name='notification_attempts')
    op.drop_index(op.f('ix_notification_attempts_notification_id'), table_name='notification_attempts')
    op.drop_table('notification_attempts')
    op.drop_index(
        'ix_notifications_due',
        table_name='notifications',
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_column('notifications', 'next_attempt_at')
    op.drop_constraint(op.f('ck_channels_type'), 'channels', type_='check')
    op.create_check_constraint(
        op.f('ck_channels_type'),
        'channels',
        "type IN ('email', 'slack', 'telegram')",
    )
