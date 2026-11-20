"""Dodo subscription state and webhook ids.

``subscriptions`` is one row per workspace. It stores billing identifiers,
never a card number. ``billing_events`` is not a tenant table. A repeated
``webhook_id`` is how a second delivery does nothing.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from alertify.db.base import Base, created_at_column, updated_at_column, uuid_pk
from alertify.db.models.enums import not_blank, null_or_not_blank


class Subscription(Base):
    """The workspace's Dodo subscription. At most one row."""

    __tablename__ = "subscriptions"
    __table_args__ = (
        UniqueConstraint("workspace_id", name="uq_subscriptions_workspace_id"),
        UniqueConstraint("dodo_subscription_id", name="uq_subscriptions_dodo_subscription_id"),
        null_or_not_blank("dodo_customer_id", "dodo_customer_id_not_blank"),
        null_or_not_blank("dodo_subscription_id", "dodo_subscription_id_not_blank"),
        null_or_not_blank("dodo_product_id", "dodo_product_id_not_blank"),
        null_or_not_blank("status", "status_not_blank"),
        CheckConstraint(
            "interval IS NULL OR interval IN ('month', 'year')",
            name="interval_known",
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    dodo_customer_id: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Dodo customer id. Not a card number.",
    )
    dodo_subscription_id: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Dodo subscription id. Not a card number.",
    )
    dodo_product_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str | None] = mapped_column(Text, nullable=True)
    interval: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_at_period_end: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    current_period_ends_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class BillingEvent(Base):
    """One accepted webhook delivery. Not scoped as a tenant row.

    ``workspace_id`` is optional and is not a foreign key, so an unknown
    workspace can still be recorded. No card data is stored.
    """

    __tablename__ = "billing_events"
    __table_args__ = (
        UniqueConstraint("webhook_id", name="uq_billing_events_webhook_id"),
        not_blank("webhook_id", "webhook_id_not_blank"),
        not_blank("event_type", "event_type_not_blank"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    webhook_id: Mapped[str] = mapped_column(Text, nullable=False)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = created_at_column()
