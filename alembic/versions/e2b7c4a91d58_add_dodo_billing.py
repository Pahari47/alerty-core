"""add Dodo billing plans, subscriptions, and webhook ids

Updates the seeded free plan to 14 days and the six free channels, then
inserts Pro and Agency. pagerduty, msteams, and apprise stay legal channel
types. They are only removed from the free plan's allowed_channels.

Downgrade drops subscriptions and billing_events. Those rows are not
restored. Workspaces on Pro or Agency are pointed back at free, those plan
rows are deleted, and free returns to 30 days with all nine channels.

Revision ID: e2b7c4a91d58
Revises: c7a2e9d14f63
Create Date: 2026-11-21 00:20:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "e2b7c4a91d58"
down_revision: str | Sequence[str] | None = "c7a2e9d14f63"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PRO_PLAN_ID = "c4e8a1d0-7b39-4f6a-8d12-1b9e3a7c5d28"
_AGENCY_PLAN_ID = "d5f9b2e1-8c40-4a7b-9e23-2c0f4b8d6e39"
_FREE_CHANNELS = (
    "CAST(ARRAY['email', 'slack', 'telegram', 'webhook', 'discord', 'ntfy'] AS text[])"
)
_PAID_CHANNELS = (
    "CAST(ARRAY['email', 'slack', 'telegram', 'webhook', 'discord', 'ntfy', "
    "'pagerduty', 'msteams', 'apprise'] AS text[])"
)


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(
        "UPDATE plans SET "
        "name = 'Free', "
        "is_default = true, "
        "max_monitors = 20, "
        "min_interval_seconds = 60, "
        "history_retention_days = 14, "
        f"allowed_channels = {_FREE_CHANNELS}, "
        "updated_at = now() "
        "WHERE code = 'free'"
    )
    op.execute(
        "INSERT INTO plans ("
        "id, code, name, is_default, max_monitors, min_interval_seconds, "
        "history_retention_days, allowed_channels"
        ") VALUES ("
        f"'{_PRO_PLAN_ID}', 'pro', 'Pro', false, 100, 60, 90, {_PAID_CHANNELS}"
        "), ("
        f"'{_AGENCY_PLAN_ID}', 'agency', 'Agency', false, 500, 60, 365, {_PAID_CHANNELS}"
        ")"
    )
    op.create_table(
        "subscriptions",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column(
            "dodo_customer_id",
            sa.Text(),
            nullable=True,
            comment="Dodo customer id. Not a card number.",
        ),
        sa.Column(
            "dodo_subscription_id",
            sa.Text(),
            nullable=True,
            comment="Dodo subscription id. Not a card number.",
        ),
        sa.Column("dodo_product_id", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=True),
        sa.Column("interval", sa.Text(), nullable=True),
        sa.Column(
            "cancel_at_period_end",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("current_period_ends_at", sa.DateTime(timezone=True), nullable=True),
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
            "dodo_customer_id IS NULL OR ("
            "dodo_customer_id = btrim(dodo_customer_id) AND char_length(dodo_customer_id) > 0)",
            name=op.f("ck_subscriptions_dodo_customer_id_not_blank"),
        ),
        sa.CheckConstraint(
            "dodo_subscription_id IS NULL OR ("
            "dodo_subscription_id = btrim(dodo_subscription_id) "
            "AND char_length(dodo_subscription_id) > 0)",
            name=op.f("ck_subscriptions_dodo_subscription_id_not_blank"),
        ),
        sa.CheckConstraint(
            "dodo_product_id IS NULL OR ("
            "dodo_product_id = btrim(dodo_product_id) AND char_length(dodo_product_id) > 0)",
            name=op.f("ck_subscriptions_dodo_product_id_not_blank"),
        ),
        sa.CheckConstraint(
            "status IS NULL OR (status = btrim(status) AND char_length(status) > 0)",
            name=op.f("ck_subscriptions_status_not_blank"),
        ),
        sa.CheckConstraint(
            "interval IS NULL OR interval IN ('month', 'year')",
            name=op.f("ck_subscriptions_interval_known"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_subscriptions_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_subscriptions")),
        sa.UniqueConstraint("workspace_id", name="uq_subscriptions_workspace_id"),
        sa.UniqueConstraint(
            "dodo_subscription_id",
            name="uq_subscriptions_dodo_subscription_id",
        ),
    )
    op.create_table(
        "billing_events",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("webhook_id", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "webhook_id = btrim(webhook_id) AND char_length(webhook_id) > 0",
            name=op.f("ck_billing_events_webhook_id_not_blank"),
        ),
        sa.CheckConstraint(
            "event_type = btrim(event_type) AND char_length(event_type) > 0",
            name=op.f("ck_billing_events_event_type_not_blank"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_billing_events")),
        sa.UniqueConstraint("webhook_id", name="uq_billing_events_webhook_id"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("billing_events")
    op.drop_table("subscriptions")
    op.execute(
        "UPDATE workspaces SET "
        "plan_id = (SELECT id FROM plans WHERE code = 'free'), "
        "updated_at = now() "
        "WHERE plan_id IN (SELECT id FROM plans WHERE code IN ('pro', 'agency'))"
    )
    op.execute("DELETE FROM plans WHERE code IN ('pro', 'agency')")
    op.execute(
        "UPDATE plans SET "
        "history_retention_days = 30, "
        f"allowed_channels = {_PAID_CHANNELS}, "
        "updated_at = now() "
        "WHERE code = 'free'"
    )
