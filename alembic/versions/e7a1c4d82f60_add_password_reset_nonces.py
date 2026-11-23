"""add password reset nonces

A successful reset inserts the nonce in the same transaction as the new
password. Email verification tokens are not stored. There is no backfill.

Downgrade drops the table. A spent link can be used again until its
original expiry, because the nonce row is gone.

Revision ID: e7a1c4d82f60
Revises: c5e8a2b91d47
Create Date: 2026-11-23 13:45:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "e7a1c4d82f60"
down_revision: str | Sequence[str] | None = "c5e8a2b91d47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "password_reset_nonces",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column(
            "nonce",
            sa.String(length=128),
            nullable=False,
            comment="Single-use password reset nonce. Never logged.",
        ),
        sa.Column(
            "expires_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="The token's original expiry. An expired nonce is rejected.",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "nonce = btrim(nonce) AND char_length(nonce) BETWEEN 1 AND 128",
            name=op.f("ck_password_reset_nonces_nonce_trimmed"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_password_reset_nonces_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_password_reset_nonces")),
        sa.UniqueConstraint("nonce", name=op.f("uq_password_reset_nonces_nonce")),
    )
    op.create_index(
        op.f("ix_password_reset_nonces_user_id"),
        "password_reset_nonces",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_password_reset_nonces_expires_at"),
        "password_reset_nonces",
        ["expires_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        op.f("ix_password_reset_nonces_expires_at"),
        table_name="password_reset_nonces",
    )
    op.drop_index(
        op.f("ix_password_reset_nonces_user_id"),
        table_name="password_reset_nonces",
    )
    op.drop_table("password_reset_nonces")
