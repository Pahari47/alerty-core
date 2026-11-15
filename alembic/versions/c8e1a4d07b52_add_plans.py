"""add plans and workspaces.plan_id

Creates the product catalog and seeds the free plan, then points every
existing workspace at that row before plan_id becomes required.

Downgrade drops workspaces.plan_id and the plans table. It does not copy
plan assignments anywhere else.

Revision ID: c8e1a4d07b52
Revises: a1c7e5b83f40
Create Date: 2026-11-15 20:55:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'c8e1a4d07b52'
down_revision: str | Sequence[str] | None = 'a1c7e5b83f40'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FREE_PLAN_ID = "b7c1e4a0-6d28-4f5a-9c31-0a8e2f6d4b17"
_ALLOWED_CHANNELS_CHECK = (
    "allowed_channels <@ CAST(ARRAY['email', 'slack', 'telegram', 'webhook'] AS text[]) "
    "AND cardinality(array_positions(allowed_channels, CAST('email' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('slack' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('telegram' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('webhook' AS text))) <= 1"
)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'plans',
        sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('code', sa.String(length=32), nullable=False),
        sa.Column('name', sa.String(length=200), nullable=False),
        sa.Column('is_default', sa.Boolean(), nullable=False),
        sa.Column('max_monitors', sa.Integer(), nullable=False),
        sa.Column('min_interval_seconds', sa.Integer(), nullable=False),
        sa.Column('history_retention_days', sa.Integer(), nullable=False),
        sa.Column('allowed_channels', postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('code = btrim(code) AND char_length(code) > 0', name=op.f('ck_plans_code_not_blank')),
        sa.CheckConstraint('name = btrim(name) AND char_length(name) > 0', name=op.f('ck_plans_name_not_blank')),
        sa.CheckConstraint('max_monitors >= 0', name=op.f('ck_plans_max_monitors_non_negative')),
        sa.CheckConstraint(
            'min_interval_seconds >= 60 AND min_interval_seconds <= 2592000',
            name=op.f('ck_plans_min_interval_seconds_bounds'),
        ),
        sa.CheckConstraint(
            'history_retention_days >= 1 AND history_retention_days <= 3650',
            name=op.f('ck_plans_history_retention_days_bounds'),
        ),
        sa.CheckConstraint(_ALLOWED_CHANNELS_CHECK, name=op.f('ck_plans_allowed_channels_known')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_plans')),
        sa.UniqueConstraint('code', name=op.f('uq_plans_code')),
    )
    op.create_index(
        'uq_plans_one_default',
        'plans',
        ['is_default'],
        unique=True,
        postgresql_where=sa.text('is_default'),
    )
    op.execute(
        "INSERT INTO plans ("
        "id, code, name, is_default, max_monitors, min_interval_seconds, "
        "history_retention_days, allowed_channels"
        ") VALUES ("
        f"'{_FREE_PLAN_ID}', 'free', 'Free', true, 20, 60, 30, "
        "CAST(ARRAY['email', 'slack', 'telegram', 'webhook'] AS text[])"
        ")"
    )
    op.add_column('workspaces', sa.Column('plan_id', sa.UUID(), nullable=True))
    op.execute(
        f"UPDATE workspaces SET plan_id = '{_FREE_PLAN_ID}' WHERE plan_id IS NULL"
    )
    op.alter_column('workspaces', 'plan_id', existing_type=sa.UUID(), nullable=False)
    op.create_index(op.f('ix_workspaces_plan_id'), 'workspaces', ['plan_id'], unique=False)
    op.create_foreign_key(
        op.f('fk_workspaces_plan_id_plans'),
        'workspaces',
        'plans',
        ['plan_id'],
        ['id'],
        ondelete='RESTRICT',
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f('fk_workspaces_plan_id_plans'), 'workspaces', type_='foreignkey')
    op.drop_index(op.f('ix_workspaces_plan_id'), table_name='workspaces')
    op.drop_column('workspaces', 'plan_id')
    op.drop_index(
        'uq_plans_one_default',
        table_name='plans',
        postgresql_where=sa.text('is_default'),
    )
    op.drop_table('plans')
