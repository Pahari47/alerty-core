"""add badges

Existing monitors, projects, and tags already stored on monitors each get a
badge. Tokens are generated in Python. Downgrade drops the badges table.
Those tokens are not restored. A later upgrade mints new ones.

Revision ID: b6c2e9a41d80
Revises: e7b4d2a91c58
Create Date: 2026-11-16 17:40:00.000000

"""
from collections.abc import Sequence

import secrets

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'b6c2e9a41d80'
down_revision: str | Sequence[str] | None = 'e7b4d2a91c58'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SHAPE = (
    "(kind = 'monitor' AND monitor_id IS NOT NULL AND project_id IS NULL AND tag IS NULL) "
    "OR (kind = 'project' AND project_id IS NOT NULL AND monitor_id IS NULL AND tag IS NULL) "
    "OR (kind = 'tag' AND monitor_id IS NULL AND project_id IS NULL "
    "AND tag IS NOT NULL AND tag = btrim(tag) AND char_length(tag) > 0)"
)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'badges',
        sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('workspace_id', sa.UUID(), nullable=False),
        sa.Column(
            'token',
            sa.String(length=128),
            nullable=False,
            comment='Random secret in the badge URL. Not the monitor id and not the ping token.',
        ),
        sa.Column('kind', sa.String(length=32), nullable=False),
        sa.Column('monitor_id', sa.UUID(), nullable=True),
        sa.Column('project_id', sa.UUID(), nullable=True),
        sa.Column('tag', sa.String(length=32), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("kind IN ('monitor', 'project', 'tag')", name=op.f('ck_badges_kind')),
        sa.CheckConstraint(
            'token = btrim(token) AND char_length(token) >= 32',
            name=op.f('ck_badges_token_secret'),
        ),
        sa.CheckConstraint(_SHAPE, name=op.f('ck_badges_shape')),
        sa.ForeignKeyConstraint(
            ['monitor_id'],
            ['monitors.id'],
            name=op.f('fk_badges_monitor_id_monitors'),
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['project_id'],
            ['projects.id'],
            name=op.f('fk_badges_project_id_projects'),
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['workspace_id'],
            ['workspaces.id'],
            name=op.f('fk_badges_workspace_id_workspaces'),
            ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_badges')),
        sa.UniqueConstraint('token', name=op.f('uq_badges_token')),
    )
    op.create_index(op.f('ix_badges_workspace_id'), 'badges', ['workspace_id'], unique=False)
    op.create_index(
        'uq_badges_monitor_id',
        'badges',
        ['monitor_id'],
        unique=True,
        postgresql_where=sa.text('monitor_id IS NOT NULL'),
    )
    op.create_index(
        'uq_badges_project_id',
        'badges',
        ['project_id'],
        unique=True,
        postgresql_where=sa.text('project_id IS NOT NULL'),
    )
    op.create_index(
        'uq_badges_workspace_id_tag',
        'badges',
        ['workspace_id', 'tag'],
        unique=True,
        postgresql_where=sa.text('tag IS NOT NULL'),
    )
    _backfill_badges()


def downgrade() -> None:
    """Drop the badges table. Stored tokens are not restored."""
    op.drop_index(
        'uq_badges_workspace_id_tag',
        table_name='badges',
        postgresql_where=sa.text('tag IS NOT NULL'),
    )
    op.drop_index(
        'uq_badges_project_id',
        table_name='badges',
        postgresql_where=sa.text('project_id IS NOT NULL'),
    )
    op.drop_index(
        'uq_badges_monitor_id',
        table_name='badges',
        postgresql_where=sa.text('monitor_id IS NOT NULL'),
    )
    op.drop_index(op.f('ix_badges_workspace_id'), table_name='badges')
    op.drop_table('badges')


def _backfill_badges() -> None:
    bind = op.get_bind()
    used: set[str] = set()
    monitors = bind.execute(sa.text('SELECT id, workspace_id FROM monitors')).all()
    _insert(
        bind,
        """
        INSERT INTO badges (workspace_id, token, kind, monitor_id)
        VALUES (:workspace_id, :token, 'monitor', :monitor_id)
        """,
        [
            {
                'workspace_id': row.workspace_id,
                'token': _token(used),
                'monitor_id': row.id,
            }
            for row in monitors
        ],
    )
    projects = bind.execute(sa.text('SELECT id, workspace_id FROM projects')).all()
    _insert(
        bind,
        """
        INSERT INTO badges (workspace_id, token, kind, project_id)
        VALUES (:workspace_id, :token, 'project', :project_id)
        """,
        [
            {
                'workspace_id': row.workspace_id,
                'token': _token(used),
                'project_id': row.id,
            }
            for row in projects
        ],
    )
    tags = bind.execute(
        sa.text(
            """
            SELECT DISTINCT workspace_id, tag
            FROM monitors
            CROSS JOIN LATERAL unnest(tags) AS tag
            WHERE tag = btrim(tag) AND char_length(tag) > 0
            """
        )
    ).all()
    _insert(
        bind,
        """
        INSERT INTO badges (workspace_id, token, kind, tag)
        VALUES (:workspace_id, :token, 'tag', :tag)
        """,
        [
            {
                'workspace_id': row.workspace_id,
                'token': _token(used),
                'tag': row.tag,
            }
            for row in tags
        ],
    )


def _insert(bind: sa.Connection, statement: str, rows: list[dict[str, object]]) -> None:
    if not rows:
        return
    bind.execute(sa.text(statement), rows)


def _token(used: set[str]) -> str:
    for _ in range(8):
        token = secrets.token_urlsafe(32)
        if len(token) >= 32 and token == token.strip() and token not in used:
            used.add(token)
            return token
    raise RuntimeError('Could not generate a badge token')
