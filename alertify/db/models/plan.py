"""Product catalog. Not a tenant table: there is no workspace_id."""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from alertify.db.base import Base, created_at_column, updated_at_column, uuid_pk
from alertify.db.models.enums import ChannelType, not_blank

# Valid channel tokens only, each at most once. An empty array is allowed.
# The plan's own allowed set is a row, not this check.
_CHANNEL_NAMES = tuple(member.value for member in ChannelType)
_ALLOWED_CHANNELS_CHECK = " AND ".join(
    [
        "allowed_channels <@ CAST(ARRAY[{}] AS text[])".format(
            ", ".join(f"'{name}'" for name in _CHANNEL_NAMES)
        ),
        *(
            "cardinality(array_positions(allowed_channels, "
            f"CAST('{name}' AS text))) <= 1"
            for name in _CHANNEL_NAMES
        ),
    ]
)


class Plan(Base):
    """One sellable set of limits. At most one row is the default."""

    __tablename__ = "plans"
    __table_args__ = (
        not_blank("code", "code_not_blank"),
        not_blank("name", "name_not_blank"),
        CheckConstraint("max_monitors >= 0", name="max_monitors_non_negative"),
        CheckConstraint(
            "min_interval_seconds >= 60 AND min_interval_seconds <= 2592000",
            name="min_interval_seconds_bounds",
        ),
        CheckConstraint(
            "history_retention_days >= 1 AND history_retention_days <= 3650",
            name="history_retention_days_bounds",
        ),
        CheckConstraint(_ALLOWED_CHANNELS_CHECK, name="allowed_channels_known"),
        Index(
            "uq_plans_one_default",
            "is_default",
            unique=True,
            postgresql_where=text("is_default"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False)
    max_monitors: Mapped[int] = mapped_column(Integer, nullable=False)
    min_interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    history_retention_days: Mapped[int] = mapped_column(Integer, nullable=False)
    allowed_channels: Mapped[list[str]] = mapped_column(ARRAY(Text()), nullable=False)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
