"""Store one dashboard feedback message.

Flushes and does not commit. The message is stripped before it is checked
or stored. This module does not log the message.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.feedback import Feedback
from alertify.feedback.errors import InvalidFeedback

_MIN_LENGTH = 1
_MAX_LENGTH = 4000


async def create_feedback(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    message: str,
) -> Feedback:
    """Insert one row for this workspace and user and return it."""
    row = Feedback(
        workspace_id=workspace_id,
        user_id=user_id,
        message=_require_message(message),
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    return row


def _require_message(message: str) -> str:
    if not isinstance(message, str):
        raise InvalidFeedback
    trimmed = message.strip()
    if not _MIN_LENGTH <= len(trimmed) <= _MAX_LENGTH:
        raise InvalidFeedback
    return trimmed
