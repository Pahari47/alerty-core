"""add email verification time and session version on users

Existing rows stay unverified. Their session version is 0, so a cookie
issued before this column still matches.

Downgrade drops both columns. A stored verification time is not restored,
and outstanding session versions are forgotten.

Revision ID: b8e4c1a72f90
Revises: c1e9a4b72f58
Create Date: 2026-11-21 15:30:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "b8e4c1a72f90"
down_revision: str | Sequence[str] | None = "c1e9a4b72f58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "users",
        sa.Column(
            "email_verified_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the email address was verified. Null until then.",
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "session_version",
            sa.Integer(),
            nullable=False,
            server_default="0",
            comment="Incremented to revoke session cookies.",
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("users", "session_version")
    op.drop_column("users", "email_verified_at")
