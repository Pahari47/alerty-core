"""add the Google profile image URL on users

Existing accounts stay without a picture. A later Google sign-in can fill it.

Downgrade drops the column. A stored URL is not restored.

Revision ID: a7d3e1c84b20
Revises: e1b7c4a90d25
Create Date: 2026-11-17 18:55:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "a7d3e1c84b20"
down_revision: str | Sequence[str] | None = "e1b7c4a90d25"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "users",
        sa.Column(
            "picture_url",
            sa.String(length=2048),
            nullable=True,
            comment="Google profile image URL. Null for a password account.",
        ),
    )
    op.create_check_constraint(
        "picture_url_https",
        "users",
        "picture_url IS NULL OR ("
        "picture_url = btrim(picture_url) "
        "AND char_length(picture_url) > 0 "
        "AND picture_url LIKE 'https://%'"
        ")",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint("picture_url_https", "users", type_="check")
    op.drop_column("users", "picture_url")
