"""add projects.ping_key and monitors.slug

Existing projects are backfilled with a secret that is not already a ping
token, a badge token, or another ping key. Existing monitors stay null, so
they have no slug. There is no unique index on the slug.

Downgrade drops both columns. Stored keys and slugs are not restored. A later
upgrade generates new ping keys.

Revision ID: d5b8e2a41c70
Revises: c9e4b7a21d58
Create Date: 2026-11-18 15:10:00.000000

"""
from collections.abc import Sequence

import secrets

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "d5b8e2a41c70"
down_revision: str | Sequence[str] | None = "c9e4b7a21d58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KEY_ATTEMPTS = 8


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "projects",
        sa.Column(
            "ping_key",
            sa.String(length=128),
            nullable=True,
            comment="Random secret for slug ping URLs. Not a monitor ping token or a badge token.",
        ),
    )
    _backfill_ping_keys()
    op.alter_column("projects", "ping_key", nullable=False)
    op.create_check_constraint(
        op.f("ck_projects_ping_key_secret"),
        "projects",
        "ping_key = btrim(ping_key) AND char_length(ping_key) >= 32",
    )
    op.create_unique_constraint(op.f("uq_projects_ping_key"), "projects", ["ping_key"])
    op.add_column(
        "monitors",
        sa.Column(
            "slug",
            sa.String(length=100),
            nullable=True,
            comment="Optional name in the project slug ping URL. Null when the monitor has no slug.",
        ),
    )
    op.create_check_constraint(
        op.f("ck_monitors_slug_shape"),
        "monitors",
        "slug IS NULL OR ("
        "project_id IS NOT NULL "
        "AND slug ~ '^[a-z0-9_-]+$' "
        "AND char_length(slug) <= 100)",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f("ck_monitors_slug_shape"), "monitors", type_="check")
    op.drop_column("monitors", "slug")
    op.drop_constraint(op.f("uq_projects_ping_key"), "projects", type_="unique")
    op.drop_constraint(op.f("ck_projects_ping_key_secret"), "projects", type_="check")
    op.drop_column("projects", "ping_key")


def _backfill_ping_keys() -> None:
    """Give every existing project a secret that does not collide."""
    connection = op.get_bind()
    used: set[str] = set()
    for statement in (
        "SELECT ping_token FROM monitors",
        "SELECT token FROM badges",
    ):
        rows = connection.execute(sa.text(statement))
        used.update(row[0] for row in rows if row[0])
    projects = connection.execute(sa.text("SELECT id FROM projects WHERE ping_key IS NULL"))
    for row in projects:
        ping_key = _fresh_key(used)
        connection.execute(
            sa.text("UPDATE projects SET ping_key = :ping_key WHERE id = :id"),
            {"ping_key": ping_key, "id": row[0]},
        )


def _fresh_key(used: set[str]) -> str:
    for _ in range(_KEY_ATTEMPTS):
        candidate = secrets.token_urlsafe(32)
        if len(candidate) >= 32 and candidate == candidate.strip() and candidate not in used:
            used.add(candidate)
            return candidate
    raise RuntimeError("Could not generate a project ping key")
