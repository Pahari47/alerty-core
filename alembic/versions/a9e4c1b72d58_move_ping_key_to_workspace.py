"""move the ping key onto the workspace

Adds a nullable unique workspaces.ping_key. Existing rows stay null.
Drops projects.ping_key without copying those secrets. A slug URL that
used a project key stops working until the account generates a workspace
key. Adds a partial unique index on monitors (workspace_id, slug) where
the slug is not null. Existing monitors are left as they are, including
a null project_id. No Default project is created for an existing workspace.

Downgrade drops the slug index and the workspace ping key. Those keys are
not restored. It adds projects.ping_key back as a new secret for each
project, not the value that was dropped.

Revision ID: a9e4c1b72d58
Revises: e8c4a1f92b37
Create Date: 2026-11-19 21:10:00.000000

"""
from collections.abc import Sequence

import secrets

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "a9e4c1b72d58"
down_revision: str | Sequence[str] | None = "e8c4a1f92b37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KEY_ATTEMPTS = 8
_SLUG_INDEX = "uq_monitors_workspace_id_slug"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "workspaces",
        sa.Column(
            "ping_key",
            sa.String(length=128),
            nullable=True,
            comment="Random secret for slug ping URLs. Null until the account generates one.",
        ),
    )
    op.create_check_constraint(
        op.f("ck_workspaces_ping_key_secret"),
        "workspaces",
        "ping_key IS NULL OR (ping_key = btrim(ping_key) AND char_length(ping_key) >= 32)",
    )
    op.create_unique_constraint(op.f("uq_workspaces_ping_key"), "workspaces", ["ping_key"])
    op.drop_constraint(op.f("uq_projects_ping_key"), "projects", type_="unique")
    op.drop_constraint(op.f("ck_projects_ping_key_secret"), "projects", type_="check")
    op.drop_column("projects", "ping_key")
    op.create_index(
        _SLUG_INDEX,
        "monitors",
        ["workspace_id", "slug"],
        unique=True,
        postgresql_where=sa.text("slug IS NOT NULL"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(_SLUG_INDEX, table_name="monitors")
    op.add_column(
        "projects",
        sa.Column(
            "ping_key",
            sa.String(length=128),
            nullable=True,
            comment="Random secret for slug ping URLs. Not a monitor ping token or a badge token.",
        ),
    )
    _backfill_project_ping_keys()
    op.alter_column("projects", "ping_key", nullable=False)
    op.create_check_constraint(
        op.f("ck_projects_ping_key_secret"),
        "projects",
        "ping_key = btrim(ping_key) AND char_length(ping_key) >= 32",
    )
    op.create_unique_constraint(op.f("uq_projects_ping_key"), "projects", ["ping_key"])
    op.drop_constraint(op.f("uq_workspaces_ping_key"), "workspaces", type_="unique")
    op.drop_constraint(op.f("ck_workspaces_ping_key_secret"), "workspaces", type_="check")
    op.drop_column("workspaces", "ping_key")


def _backfill_project_ping_keys() -> None:
    """Give every project a new secret. The dropped keys are not restored."""
    connection = op.get_bind()
    used: set[str] = set()
    for statement in (
        "SELECT ping_token FROM monitors",
        "SELECT token FROM badges",
        "SELECT ping_key FROM workspaces WHERE ping_key IS NOT NULL",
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
