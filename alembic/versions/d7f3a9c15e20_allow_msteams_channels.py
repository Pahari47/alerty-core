"""allow msteams channels

Widens the plans and channels checks so msteams is a known token, then
appends msteams to the free plan when that row does not already list it.
Other plan rows are left unchanged.

Downgrade removes msteams from every plan's allowed_channels and restores
the previous checks. It deletes no channel rows. Restoring ck_channels_type
fails if any channel still has type msteams, and that failure rolls the
downgrade back.

Revision ID: d7f3a9c15e20
Revises: c6d1f8a24e90
Create Date: 2026-11-18 22:00:00.000000

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7f3a9c15e20"
down_revision: str | Sequence[str] | None = "c6d1f8a24e90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PLANS_CHECK = "ck_plans_allowed_channels_known"
_CHANNELS_CHECK = "ck_channels_type"
_PLANS_BEFORE = (
    "allowed_channels <@ CAST(ARRAY['email', 'slack', 'telegram', 'webhook', 'discord', 'ntfy', 'pagerduty'] AS text[]) "
    "AND cardinality(array_positions(allowed_channels, CAST('email' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('slack' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('telegram' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('webhook' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('discord' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('ntfy' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('pagerduty' AS text))) <= 1"
)
_PLANS_AFTER = (
    "allowed_channels <@ CAST(ARRAY['email', 'slack', 'telegram', 'webhook', 'discord', 'ntfy', 'pagerduty', 'msteams'] AS text[]) "
    "AND cardinality(array_positions(allowed_channels, CAST('email' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('slack' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('telegram' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('webhook' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('discord' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('ntfy' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('pagerduty' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('msteams' AS text))) <= 1"
)
_CHANNELS_BEFORE = (
    "type IN ('email', 'slack', 'telegram', 'webhook', 'discord', 'ntfy', 'pagerduty')"
)
_CHANNELS_AFTER = (
    "type IN ('email', 'slack', 'telegram', 'webhook', 'discord', 'ntfy', 'pagerduty', 'msteams')"
)


def upgrade() -> None:
    """Upgrade schema."""
    _replace_check("plans", _PLANS_CHECK, _PLANS_AFTER)
    _replace_check("channels", _CHANNELS_CHECK, _CHANNELS_AFTER)
    op.execute(
        "UPDATE plans "
        "SET allowed_channels = allowed_channels || CAST(ARRAY['msteams'] AS text[]), "
        "updated_at = now() "
        "WHERE code = 'free' "
        "AND NOT ('msteams' = ANY (allowed_channels))"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(
        "UPDATE plans "
        "SET allowed_channels = array_remove(allowed_channels, 'msteams'), "
        "updated_at = now() "
        "WHERE 'msteams' = ANY (allowed_channels)"
    )
    _replace_check("plans", _PLANS_CHECK, _PLANS_BEFORE)
    _replace_check("channels", _CHANNELS_CHECK, _CHANNELS_BEFORE)


def _replace_check(table: str, name: str, expression: str) -> None:
    op.drop_constraint(op.f(name), table, type_="check")
    op.create_check_constraint(op.f(name), table, expression)
