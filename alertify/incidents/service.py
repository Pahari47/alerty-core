"""List incidents for a monitor. Reads do not commit."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.monitoring import Incident
from alertify.monitors.service import get_monitor

_LATEST = 20


async def list_incidents(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
) -> list[Incident]:
    """Return the latest 20 incidents for this monitor, newest first.

    A monitor outside the workspace raises the same error as a missing id.
    An open incident has a null ``resolved_at``.
    """
    await get_monitor(session, workspace_id, monitor_id)
    statement = (
        select(Incident)
        .where(
            Incident.workspace_id == workspace_id,
            Incident.monitor_id == monitor_id,
        )
        .order_by(Incident.started_at.desc(), Incident.id.desc())
        .limit(_LATEST)
    )
    return list(await session.scalars(statement))
