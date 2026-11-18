"""allow ntfy channels

Widens the plans and channels checks so ntfy is a known token, then
appends ntfy to the free plan when that row does not already list it.
Other plan rows are left unchanged.

Downgrade removes ntfy from every plan's allowed_channels and restores
the previous checks. It deletes no channel rows. Restoring ck_channels_type
fails if any channel still has type ntfy, and that failure rolls the
downgrade back.

Revision ID: f4a8c2e91d70
Revises: e5b8c2d41a90
Create Date: 2026-11-18 19:40:00.000000

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f4a8c2e91d70"
down_revision: str | Sequence[str] | None = "e5b8c2d41a90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PLANS_CHECK = "ck_plans_allowed_channels_known"
_CHANNELS_CHECK = "ck_channels_type"
_PLANS_BEFORE = (
    "allowed_channels <@ CAST(ARRAY['email', 'slack', 'telegram', 'webhook', 'discord'] AS text[]) "
    "AND cardinality(array_positions(allowed_channels, CAST('email' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('slack' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('telegram' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('webhook' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('discord' AS text))) <= 1"
)
_PLANS_AFTER = (
    "allowed_channels <@ CAST(ARRAY['email', 'slack', 'telegram', 'webhook', 'discord', 'ntfy'] AS text[]) "
    "AND cardinality(array_positions(allowed_channels, CAST('email' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('slack' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('telegram' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('webhook' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('discord' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('ntfy' AS text))) <= 1"
)
_CHANNELS_BEFORE = "type IN ('email', 'slack', 'telegram', 'webhook', 'discord')"
_CHANNELS_AFTER = "type IN ('email', 'slack', 'telegram', 'webhook', 'discord', 'ntfy')"


def upgrade() -> None:
    """Upgrade schema."""
    _replace_check("plans", _PLANS_CHECK, _PLANS_AFTER)
    _replace_check("channels", _CHANNELS_CHECK, _CHANNELS_AFTER)
    op.execute(
        "UPDATE plans "
        "SET allowed_channels = allowed_channels || CAST(ARRAY['ntfy'] AS text[]), "
        "updated_at = now() "
        "WHERE code = 'free' "
        "AND NOT ('ntfy' = ANY (allowed_channels))"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(
        "UPDATE plans "
        "SET allowed_channels = array_remove(allowed_channels, 'ntfy'), "
        "updated_at = now() "
        "WHERE 'ntfy' = ANY (allowed_channels)"
    )
    _replace_check("plans", _PLANS_CHECK, _PLANS_BEFORE)
    _replace_check("channels", _CHANNELS_CHECK, _CHANNELS_BEFORE)


def _replace_check(table: str, name: str, expression: str) -> None:
    op.drop_constraint(op.f(name), table, type_="check")
    op.create_check_constraint(op.f(name), table, expression)
