"""allow pagerduty channels

Widens the plans and channels checks so pagerduty is a known token, then
appends pagerduty to the free plan when that row does not already list it.
Other plan rows are left unchanged.

Downgrade removes pagerduty from every plan's allowed_channels and restores
the previous checks. It deletes no channel rows. Restoring ck_channels_type
fails if any channel still has type pagerduty, and that failure rolls the
downgrade back.

Revision ID: c6d1f8a24e90
Revises: f4a8c2e91d70
Create Date: 2026-11-18 21:00:00.000000

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c6d1f8a24e90"
down_revision: str | Sequence[str] | None = "f4a8c2e91d70"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PLANS_CHECK = "ck_plans_allowed_channels_known"
_CHANNELS_CHECK = "ck_channels_type"
_PLANS_BEFORE = (
    "allowed_channels <@ CAST(ARRAY['email', 'slack', 'telegram', 'webhook', 'discord', 'ntfy'] AS text[]) "
    "AND cardinality(array_positions(allowed_channels, CAST('email' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('slack' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('telegram' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('webhook' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('discord' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('ntfy' AS text))) <= 1"
)
_PLANS_AFTER = (
    "allowed_channels <@ CAST(ARRAY['email', 'slack', 'telegram', 'webhook', 'discord', 'ntfy', 'pagerduty'] AS text[]) "
    "AND cardinality(array_positions(allowed_channels, CAST('email' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('slack' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('telegram' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('webhook' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('discord' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('ntfy' AS text))) <= 1 "
    "AND cardinality(array_positions(allowed_channels, CAST('pagerduty' AS text))) <= 1"
)
_CHANNELS_BEFORE = "type IN ('email', 'slack', 'telegram', 'webhook', 'discord', 'ntfy')"
_CHANNELS_AFTER = "type IN ('email', 'slack', 'telegram', 'webhook', 'discord', 'ntfy', 'pagerduty')"


def upgrade() -> None:
    """Upgrade schema."""
    _replace_check("plans", _PLANS_CHECK, _PLANS_AFTER)
    _replace_check("channels", _CHANNELS_CHECK, _CHANNELS_AFTER)
    op.execute(
        "UPDATE plans "
        "SET allowed_channels = allowed_channels || CAST(ARRAY['pagerduty'] AS text[]), "
        "updated_at = now() "
        "WHERE code = 'free' "
        "AND NOT ('pagerduty' = ANY (allowed_channels))"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(
        "UPDATE plans "
        "SET allowed_channels = array_remove(allowed_channels, 'pagerduty'), "
        "updated_at = now() "
        "WHERE 'pagerduty' = ANY (allowed_channels)"
    )
    _replace_check("plans", _PLANS_CHECK, _PLANS_BEFORE)
    _replace_check("channels", _CHANNELS_CHECK, _CHANNELS_BEFORE)


def _replace_check(table: str, name: str, expression: str) -> None:
    op.drop_constraint(op.f(name), table, type_="check")
    op.create_check_constraint(op.f(name), table, expression)
