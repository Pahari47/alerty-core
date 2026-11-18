"""add keyword filtering and pings.kind ignored

Existing monitors get filtering off, three empty keyword lists, and
``keyword_no_match`` failure. The server defaults fill those rows. There is
no other backfill.

Downgrade deletes ignored pings so the previous kind check can be restored,
then drops the keyword columns. Those rows and any stored lists are not
restored.

Revision ID: b7e1a4c90f28
Revises: f6a2c8d14e37
Create Date: 2026-11-18 16:10:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "b7e1a4c90f28"
down_revision: str | Sequence[str] | None = "f6a2c8d14e37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "monitors",
        sa.Column(
            "keyword_filtering",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
            comment="When true, a POST of the success URL is classified by keyword lists.",
        ),
    )
    op.add_column(
        "monitors",
        sa.Column(
            "failure_keywords",
            sa.Text(),
            server_default=sa.text("''"),
            nullable=False,
            comment="Comma-separated failure substrings. Empty matches nothing.",
        ),
    )
    op.add_column(
        "monitors",
        sa.Column(
            "success_keywords",
            sa.Text(),
            server_default=sa.text("''"),
            nullable=False,
            comment="Comma-separated success substrings. Empty matches nothing.",
        ),
    )
    op.add_column(
        "monitors",
        sa.Column(
            "start_keywords",
            sa.Text(),
            server_default=sa.text("''"),
            nullable=False,
            comment="Comma-separated start substrings. Empty matches nothing.",
        ),
    )
    op.add_column(
        "monitors",
        sa.Column(
            "keyword_no_match",
            sa.String(length=16),
            server_default=sa.text("'failure'"),
            nullable=False,
            comment="failure or ignore when no keyword list matches a filtered POST.",
        ),
    )
    op.create_check_constraint(
        op.f("ck_monitors_keyword_lists"),
        "monitors",
        "char_length(failure_keywords) <= 2000 "
        "AND char_length(success_keywords) <= 2000 "
        "AND char_length(start_keywords) <= 2000",
    )
    op.create_check_constraint(
        op.f("ck_monitors_keyword_no_match"),
        "monitors",
        "keyword_no_match IN ('failure', 'ignore')",
    )
    op.drop_constraint(op.f("ck_pings_kind"), "pings", type_="check")
    op.create_check_constraint(
        op.f("ck_pings_kind"),
        "pings",
        "kind IN ('success', 'start', 'fail', 'log', 'ignored')",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DELETE FROM pings WHERE kind = 'ignored'")
    op.drop_constraint(op.f("ck_pings_kind"), "pings", type_="check")
    op.create_check_constraint(
        op.f("ck_pings_kind"),
        "pings",
        "kind IN ('success', 'start', 'fail', 'log')",
    )
    op.drop_constraint(op.f("ck_monitors_keyword_lists"), "monitors", type_="check")
    op.drop_constraint(op.f("ck_monitors_keyword_no_match"), "monitors", type_="check")
    op.drop_column("monitors", "keyword_no_match")
    op.drop_column("monitors", "start_keywords")
    op.drop_column("monitors", "success_keywords")
    op.drop_column("monitors", "failure_keywords")
    op.drop_column("monitors", "keyword_filtering")
