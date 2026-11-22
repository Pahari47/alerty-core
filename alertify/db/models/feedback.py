"""A dashboard message from a signed-in user. The text is never logged."""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, Text
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from alertify.db.base import Base, created_at_column, updated_at_column, uuid_pk, workspace_fk


class Feedback(Base):
    """One message sent from the dashboard.

    ``message`` is stored trimmed and between 1 and 4000 characters.
    Deleting the workspace or the user deletes the row. There is no list route.
    """

    __tablename__ = "feedback"
    __table_args__ = (
        CheckConstraint(
            "message = btrim(message) AND char_length(message) BETWEEN 1 AND 4000",
            name="message_trimmed",
        ),
        Index("ix_feedback_workspace_id_created_at", "workspace_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    message: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="Dashboard message. Never logged.",
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
