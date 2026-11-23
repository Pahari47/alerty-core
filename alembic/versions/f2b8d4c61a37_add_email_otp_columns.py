"""add email code columns on users

Password signup stores an HMAC of a six-digit code, its expiry, and a
wrong-try count. Existing rows get a zero attempt count and no code.
There is no backfill of channels or codes.

Downgrade drops the columns. A stored code and its attempt count are
forgotten and are not restored.

Revision ID: f2b8d4c61a37
Revises: e7a1c4d82f60
Create Date: 2026-11-23 18:30:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "f2b8d4c61a37"
down_revision: str | Sequence[str] | None = "e7a1c4d82f60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "users",
        sa.Column(
            "email_otp_hash",
            sa.String(length=64),
            nullable=True,
            comment="HMAC-SHA256 hex of the current email code. The raw code is never stored.",
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "email_otp_expires_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the current email code expires. Null when no code is active.",
        ),
    )
    op.add_column(
        "users",
        sa.Column(
            "email_otp_attempts",
            sa.Integer(),
            nullable=False,
            server_default="0",
            comment="Wrong tries for the current email code. The fifth clears it.",
        ),
    )
    op.create_check_constraint(
        op.f("ck_users_email_otp_hash_hmac"),
        "users",
        "email_otp_hash IS NULL OR email_otp_hash ~ '^[0-9a-f]{64}$'",
    )
    op.create_check_constraint(
        op.f("ck_users_email_otp_attempts_non_negative"),
        "users",
        "email_otp_attempts >= 0",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(
        op.f("ck_users_email_otp_attempts_non_negative"),
        "users",
        type_="check",
    )
    op.drop_constraint(op.f("ck_users_email_otp_hash_hmac"), "users", type_="check")
    op.drop_column("users", "email_otp_attempts")
    op.drop_column("users", "email_otp_expires_at")
    op.drop_column("users", "email_otp_hash")
