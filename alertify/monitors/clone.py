"""Clone a heartbeat monitor.

The new row is inserted by ``create_monitor``, so the workspace plan's
capacity and schedule checks apply and the status is new. This module
flushes and does not commit. It does not log the ping token.
"""

import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from alertify.db.models.enums import ScheduleType
from alertify.db.models.monitoring import Monitor
from alertify.monitors.channels import list_monitor_channel_ids, replace_monitor_channels
from alertify.monitors.errors import InvalidMonitor
from alertify.monitors.groups import list_monitor_group_ids, replace_monitor_groups
from alertify.monitors.schedule import interval_of_seconds
from alertify.monitors.service import create_monitor, get_monitor

_COPY_PREFIX = "Copy of "
_NAME_MAX = 200


async def clone_monitor(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    monitor_id: uuid.UUID,
    *,
    now: datetime,
    slug: str | None = None,
) -> Monitor:
    """Insert a copy of this workspace's monitor and return it.

    The copy keeps the project, schedule, grace, tags, ``only_post``,
    description, and keyword fields. The name is ``Copy of `` plus the source
    name, cut to 200 characters so the prefix stays. The slug is ``slug``,
    not the source slug. Null means the copy has no slug. A string must be a
    legal slug and unique in the workspace. Status is new, with a new ping
    token and a new badge, and no pings or incidents. A channel set that was
    never replaced, and no attached group, stays that way. A replaced set is
    stored again, including an empty list and a disabled channel. The same
    groups are attached. Group members are not copied into the explicit
    channel ids. A source with any group is customized. A missing monitor,
    including one in another workspace, raises the same error as get. Plan
    failures raise before any row is inserted, and the source row is not
    changed.
    """
    source = await get_monitor(session, workspace_id, monitor_id)
    name = _clone_name(source.name)
    project_id = source.project_id
    tags = list(source.tags)
    grace = source.grace_period_seconds
    only_post = source.only_post
    description = source.description
    keyword_filtering = source.keyword_filtering
    failure_keywords = source.failure_keywords
    success_keywords = source.success_keywords
    start_keywords = source.start_keywords
    keyword_no_match = source.keyword_no_match
    customized = source.channels_customized
    schedule = _schedule_of(source)
    channel_ids = (
        await list_monitor_channel_ids(session, workspace_id, source.id) if customized else []
    )
    group_ids = await list_monitor_group_ids(session, workspace_id, source.id)

    cloned = await create_monitor(
        session,
        workspace_id,
        name=name,
        grace_period_seconds=grace,
        project_id=project_id,
        tags=tags,
        schedule=schedule,
        now=now,
        only_post=only_post,
        description=description,
        slug=slug,
        keyword_filtering=keyword_filtering,
        failure_keywords=failure_keywords,
        success_keywords=success_keywords,
        start_keywords=start_keywords,
        keyword_no_match=keyword_no_match,
    )
    if customized:
        cloned = await replace_monitor_channels(session, workspace_id, cloned.id, channel_ids)
    if group_ids:
        cloned = await replace_monitor_groups(session, workspace_id, cloned.id, group_ids)
    return cloned


def _clone_name(source_name: str) -> str:
    """Prefix the source name and keep the result within 200 characters."""
    return (_COPY_PREFIX + source_name)[:_NAME_MAX]


def _schedule_of(monitor: Monitor) -> object:
    """The schedule ``create_monitor`` stores, read from the source row."""
    if monitor.schedule_type == ScheduleType.INTERVAL.value:
        if monitor.interval_seconds is None:
            raise InvalidMonitor("Interval must be a whole number of seconds.")
        return interval_of_seconds(monitor.interval_seconds)
    if (
        monitor.schedule_type != ScheduleType.CRON.value
        or monitor.cron_expression is None
        or monitor.timezone is None
    ):
        raise InvalidMonitor("Cron schedule requires expression and timezone.")
    return {
        "type": "cron",
        "expression": monitor.cron_expression,
        "timezone": monitor.timezone,
    }
