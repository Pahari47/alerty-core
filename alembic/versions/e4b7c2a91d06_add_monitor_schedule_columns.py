"""add monitor schedule columns

Existing interval rows stay interval rows. ``schedule_type`` defaults to
``interval``, and ``cron_expression`` and ``timezone`` are left null.

Downgrade turns cron monitors into a 60-second interval
(``UPDATE monitors SET interval_seconds = 60 WHERE interval_seconds IS NULL``)
before ``interval_seconds`` is set NOT NULL and the old interval and grace
checks are restored. It deletes ``monitor.paused`` and ``monitor.resumed``
events so the previous events type check can be restored.

Revision ID: e4b7c2a91d06
Revises: 8f3c1ab7e2d4
Create Date: 2026-11-14 21:32:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'e4b7c2a91d06'
down_revision: str | Sequence[str] | None = '8f3c1ab7e2d4'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCHEDULE_SHAPE = (
    "(schedule_type = 'interval' AND interval_seconds IS NOT NULL "
    "AND interval_seconds >= 60 AND interval_seconds <= 2592000 "
    "AND cron_expression IS NULL AND timezone IS NULL) "
    "OR (schedule_type = 'cron' AND interval_seconds IS NULL "
    "AND cron_expression IS NOT NULL "
    "AND cron_expression = btrim(cron_expression) AND char_length(cron_expression) > 0 "
    "AND timezone IS NOT NULL AND timezone = btrim(timezone) AND char_length(timezone) > 0)"
)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'monitors',
        sa.Column(
            'schedule_type',
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'interval'"),
        ),
    )
    op.add_column(
        'monitors',
        sa.Column('cron_expression', sa.String(length=200), nullable=True),
    )
    op.add_column(
        'monitors',
        sa.Column(
            'timezone',
            sa.String(length=64),
            nullable=True,
            comment='IANA timezone name. Null for an interval schedule.',
        ),
    )
    op.add_column(
        'monitors',
        sa.Column(
            'tags',
            postgresql.ARRAY(sa.String(length=32)),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )
    op.drop_constraint(
        op.f('ck_monitors_interval_seconds_positive'),
        'monitors',
        type_='check',
    )
    op.alter_column(
        'monitors',
        'interval_seconds',
        existing_type=sa.Integer(),
        nullable=True,
    )
    op.drop_constraint(
        op.f('ck_monitors_grace_period_seconds_non_negative'),
        'monitors',
        type_='check',
    )
    op.create_check_constraint(
        op.f('ck_monitors_schedule_type'),
        'monitors',
        "schedule_type IN ('interval', 'cron')",
    )
    op.create_check_constraint(
        op.f('ck_monitors_grace_period_seconds_bounds'),
        'monitors',
        'grace_period_seconds >= 0 AND grace_period_seconds <= 604800',
    )
    op.create_check_constraint(
        op.f('ck_monitors_schedule_shape'),
        'monitors',
        _SCHEDULE_SHAPE,
    )
    op.create_check_constraint(
        op.f('ck_monitors_tags_count'),
        'monitors',
        'cardinality(tags) <= 10',
    )
    op.drop_constraint(op.f('ck_events_type'), 'events', type_='check')
    op.create_check_constraint(
        op.f('ck_events_type'),
        'events',
        "type IN ('ping.received', 'monitor.down', 'monitor.recovered', "
        "'monitor.paused', 'monitor.resumed')",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(
        "DELETE FROM events WHERE type IN ('monitor.paused', 'monitor.resumed')"
    )
    op.drop_constraint(op.f('ck_events_type'), 'events', type_='check')
    op.create_check_constraint(
        op.f('ck_events_type'),
        'events',
        "type IN ('ping.received', 'monitor.down', 'monitor.recovered')",
    )
    op.drop_constraint(op.f('ck_monitors_tags_count'), 'monitors', type_='check')
    op.drop_constraint(op.f('ck_monitors_schedule_shape'), 'monitors', type_='check')
    op.drop_constraint(
        op.f('ck_monitors_grace_period_seconds_bounds'),
        'monitors',
        type_='check',
    )
    op.drop_constraint(op.f('ck_monitors_schedule_type'), 'monitors', type_='check')
    op.execute(
        'UPDATE monitors SET interval_seconds = 60 WHERE interval_seconds IS NULL'
    )
    op.alter_column(
        'monitors',
        'interval_seconds',
        existing_type=sa.Integer(),
        nullable=False,
    )
    op.create_check_constraint(
        op.f('ck_monitors_interval_seconds_positive'),
        'monitors',
        'interval_seconds > 0',
    )
    op.create_check_constraint(
        op.f('ck_monitors_grace_period_seconds_non_negative'),
        'monitors',
        'grace_period_seconds >= 0',
    )
    op.drop_column('monitors', 'tags')
    op.drop_column('monitors', 'timezone')
    op.drop_column('monitors', 'cron_expression')
    op.drop_column('monitors', 'schedule_type')
