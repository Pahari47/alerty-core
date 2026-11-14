"""add user password hash and google sub

Revision ID: 8f3c1ab7e2d4
Revises: 54184bd088c6
Create Date: 2026-11-14 20:45:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '8f3c1ab7e2d4'
down_revision: str | Sequence[str] | None = '54184bd088c6'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'users',
        sa.Column(
            'password_hash',
            sa.String(length=255),
            nullable=True,
            comment='Password hash from pwdlib. The raw password is never stored.',
        ),
    )
    op.add_column(
        'users',
        sa.Column(
            'google_sub',
            sa.String(length=255),
            nullable=True,
            comment='Google subject (sub). Null until the user signs in with Google.',
        ),
    )
    op.create_check_constraint(
        op.f('ck_users_password_hash_not_blank'),
        'users',
        'password_hash IS NULL OR (password_hash = btrim(password_hash) AND char_length(password_hash) > 0)',
    )
    op.create_check_constraint(
        op.f('ck_users_google_sub_not_blank'),
        'users',
        'google_sub IS NULL OR (google_sub = btrim(google_sub) AND char_length(google_sub) > 0)',
    )
    op.create_unique_constraint(op.f('uq_users_google_sub'), 'users', ['google_sub'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f('uq_users_google_sub'), 'users', type_='unique')
    op.drop_constraint(op.f('ck_users_google_sub_not_blank'), 'users', type_='check')
    op.drop_constraint(op.f('ck_users_password_hash_not_blank'), 'users', type_='check')
    op.drop_column('users', 'google_sub')
    op.drop_column('users', 'password_hash')
