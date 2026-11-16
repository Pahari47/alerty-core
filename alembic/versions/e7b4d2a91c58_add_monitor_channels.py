"""add a monitor channel set

Existing monitors stay uncustomized, so they keep alerting every enabled
channel. monitor_channels holds a set only after it is replaced.

Downgrade drops the table and the column. A later upgrade starts every
monitor uncustomized again; stored memberships are not restored.

Revision ID: e7b4d2a91c58
Revises: c8e1a4d07b52
Create Date: 2026-11-16 17:10:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'e7b4d2a91c58'
down_revision: str | Sequence[str] | None = 'c8e1a4d07b52'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'monitors',
        sa.Column(
            'channels_customized',
            sa.Boolean(),
            server_default=sa.text('false'),
            nullable=False,
            comment='False means there is no stored channel set.',
        ),
    )
    op.create_table(
        'monitor_channels',
        sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('workspace_id', sa.UUID(), nullable=False),
        sa.Column('monitor_id', sa.UUID(), nullable=False),
        sa.Column('channel_id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['channel_id'], ['channels.id'], name=op.f('fk_monitor_channels_channel_id_channels'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['monitor_id'], ['monitors.id'], name=op.f('fk_monitor_channels_monitor_id_monitors'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], name=op.f('fk_monitor_channels_workspace_id_workspaces'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_monitor_channels')),
        sa.UniqueConstraint('monitor_id', 'channel_id', name='uq_monitor_channels_monitor_id_channel_id'),
    )
    op.create_index(op.f('ix_monitor_channels_channel_id'), 'monitor_channels', ['channel_id'], unique=False)
    op.create_index(op.f('ix_monitor_channels_workspace_id'), 'monitor_channels', ['workspace_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_monitor_channels_workspace_id'), table_name='monitor_channels')
    op.drop_index(op.f('ix_monitor_channels_channel_id'), table_name='monitor_channels')
    op.drop_table('monitor_channels')
    op.drop_column('monitors', 'channels_customized')
