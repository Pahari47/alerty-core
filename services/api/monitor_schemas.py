"""HTTP bodies for /v1/monitors."""

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    field_validator,
    model_serializer,
)
from pydantic.json_schema import SkipJsonSchema

from alertify.badges import MonitorBadgeLink
from alertify.config import settings
from alertify.db.models.enums import ScheduleType
from alertify.db.models.monitoring import Incident, Monitor, Ping
from alertify.incidents import IncidentHistory, MonthDowntime
from alertify.monitors.channels import AlertChannel
from alertify.monitors.slug import is_legal_slug
from services.api.badge_drawing import badge_url_for

_SECONDS_PER_HOUR = 3600
_SECONDS_PER_MINUTE = 60
_DESCRIPTION_MAX = 2000
_KEYWORD_MAX = 2000
_READ_ONLY_OMIT = ("ping_token", "ping_url", "slug_ping_url")


def _clean_slug(value: str | None) -> str | None:
    """Keep a legal slug. Null stays null. Anything else is invalid."""
    if value is None:
        return None
    if not is_legal_slug(value):
        raise ValueError(
            "Slug must be 1 to 100 characters: lowercase letters, digits, underscores, and hyphens."
        )
    return value


def _clean_description(value: str | None) -> str | None:
    """Strip a runbook. Blank is null. Longer than 2000 characters is invalid."""
    if value is None:
        return None
    trimmed = value.strip()
    if not trimmed:
        return None
    if len(trimmed) > _DESCRIPTION_MAX:
        raise ValueError("Description must be at most 2000 characters.")
    return trimmed


class MonitorCreateRequest(BaseModel):
    name: str
    grace_period_seconds: int
    project_id: uuid.UUID | None = None
    tags: list[str] = Field(default_factory=list)
    schedule: dict[str, Any]
    only_post: bool = False
    description: str | None = None
    slug: str | None = None
    keyword_filtering: StrictBool = False
    failure_keywords: str = Field(default="", max_length=_KEYWORD_MAX)
    success_keywords: str = Field(default="", max_length=_KEYWORD_MAX)
    start_keywords: str = Field(default="", max_length=_KEYWORD_MAX)
    keyword_no_match: Literal["failure", "ignore"] = "failure"

    @field_validator("description")
    @classmethod
    def _description(cls, value: str | None) -> str | None:
        return _clean_description(value)

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: str | None) -> str | None:
        return _clean_slug(value)


class MonitorUpdateRequest(BaseModel):
    name: str | None = None
    grace_period_seconds: int | None = None
    project_id: uuid.UUID | None = None
    tags: list[str] | None = None
    schedule: dict[str, Any] | None = None
    only_post: bool = False
    description: str | None = None
    slug: str | None = None
    keyword_filtering: StrictBool = False
    failure_keywords: str = Field(default="", max_length=_KEYWORD_MAX)
    success_keywords: str = Field(default="", max_length=_KEYWORD_MAX)
    start_keywords: str = Field(default="", max_length=_KEYWORD_MAX)
    keyword_no_match: Literal["failure", "ignore"] = "failure"

    @field_validator("description")
    @classmethod
    def _description(cls, value: str | None) -> str | None:
        return _clean_description(value)

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: str | None) -> str | None:
        return _clean_slug(value)


class MonitorCloneRequest(BaseModel):
    """Empty object and a null slug both leave the copy without a slug."""

    slug: str | None = None

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: str | None) -> str | None:
        return _clean_slug(value)


class MonitorChannelsRequest(BaseModel):
    channel_ids: list[uuid.UUID]


class MonitorGroupsRequest(BaseModel):
    group_ids: list[uuid.UUID]


class IntervalScheduleResponse(BaseModel):
    type: Literal["interval"]
    every: int
    unit: Literal["minutes", "hours"]


class CronScheduleResponse(BaseModel):
    type: Literal["cron"]
    expression: str
    timezone: str


ScheduleResponse = Annotated[
    IntervalScheduleResponse | CronScheduleResponse,
    Field(discriminator="type"),
]


class TagBadgeResponse(BaseModel):
    tag: str
    badge_url: str


class AlertChannelResponse(BaseModel):
    id: uuid.UUID
    name: str
    type: str
    enabled: bool


class MonitorResponse(BaseModel):
    id: uuid.UUID
    name: str
    status: str
    running: bool
    project_id: uuid.UUID | None
    project_name: str | None
    tags: list[str]
    grace_period_seconds: int
    schedule: ScheduleResponse
    ping_token: str
    ping_url: str
    slug: str | None
    slug_ping_url: str | None
    next_expected_at: datetime | None
    last_ping_at: datetime | None
    created_at: datetime
    updated_at: datetime
    channels_customized: bool
    channel_ids: list[uuid.UUID]
    group_ids: list[uuid.UUID]
    alert_channels: list[AlertChannelResponse]
    only_post: bool
    description: str | None
    keyword_filtering: bool
    failure_keywords: str
    success_keywords: str
    start_keywords: str
    keyword_no_match: str
    badge_token: str
    badge_url: str
    tag_badges: list[TagBadgeResponse]
    reveal_secrets: SkipJsonSchema[bool] = Field(default=True, exclude=True)

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A read-only caller does not receive ping URLs. Other nulls stay."""
        data = handler(self)
        if not self.reveal_secrets:
            for key in _READ_ONLY_OMIT:
                data.pop(key, None)
        return data


def to_monitor_response(
    monitor: Monitor,
    channel_ids: list[uuid.UUID],
    group_ids: list[uuid.UUID],
    link: MonitorBadgeLink,
    running: bool,
    ping_key: str | None,
    *,
    reveal_secrets: bool,
    project_name: str | None,
    alert_channels: Sequence[AlertChannel],
) -> MonitorResponse:
    """A monitor that has never had its set replaced reports no channel ids.

    ``group_ids`` is the attached groups, ordered by the caller. ``running``
    is supplied by the caller. It is not a column on the monitor.
    ``slug_ping_url`` is null when the monitor has no slug or the workspace
    has no ping key. ``ping_key`` is the workspace secret and is not logged.
    A read-only caller leaves out the ping URL fields and still receives
    ``project_name`` and ``alert_channels``. ``project_name`` is null when
    the monitor has no project in this workspace. ``alert_channels`` is the
    table's set, including a disabled channel that is selected. Config and
    secrets are not copied. ``channel_ids`` stays the explicit stored ids.
    """
    stored = list(channel_ids) if monitor.channels_customized else []
    slug = monitor.slug
    return MonitorResponse(
        id=monitor.id,
        name=monitor.name,
        status=monitor.status,
        running=running,
        project_id=monitor.project_id,
        project_name=project_name,
        tags=list(monitor.tags),
        grace_period_seconds=monitor.grace_period_seconds,
        schedule=_schedule_response(monitor),
        ping_token=monitor.ping_token,
        ping_url=ping_url_for(monitor.ping_token),
        slug=slug,
        slug_ping_url=slug_ping_url_for(ping_key, slug) if slug is not None and ping_key else None,
        next_expected_at=monitor.next_expected_at,
        last_ping_at=monitor.last_ping_at,
        created_at=monitor.created_at,
        updated_at=monitor.updated_at,
        channels_customized=monitor.channels_customized,
        channel_ids=stored,
        group_ids=list(group_ids),
        alert_channels=[
            AlertChannelResponse(
                id=channel.id,
                name=channel.name,
                type=channel.type,
                enabled=channel.enabled,
            )
            for channel in alert_channels
        ],
        only_post=monitor.only_post,
        description=monitor.description,
        keyword_filtering=monitor.keyword_filtering,
        failure_keywords=monitor.failure_keywords,
        success_keywords=monitor.success_keywords,
        start_keywords=monitor.start_keywords,
        keyword_no_match=monitor.keyword_no_match,
        badge_token=link.token,
        badge_url=badge_url_for(link.token),
        tag_badges=[
            TagBadgeResponse(tag=item.tag, badge_url=badge_url_for(item.token))
            for item in link.tag_badges
        ],
        reveal_secrets=reveal_secrets,
    )


class PingResponse(BaseModel):
    id: uuid.UUID
    kind: str
    received_at: datetime
    body: str | None
    duration_ms: int | None
    exit_code: int | None


class IncidentResponse(BaseModel):
    id: uuid.UUID
    started_at: datetime
    resolved_at: datetime | None


class MonthSummaryResponse(BaseModel):
    starts_at: datetime
    incident_count: int
    downtime_seconds: int
    uptime_percent: float


class IncidentsResponse(BaseModel):
    current_month: MonthSummaryResponse
    previous_month: MonthSummaryResponse
    incidents: list[IncidentResponse]


def to_ping_response(ping: Ping) -> PingResponse:
    return PingResponse(
        id=ping.id,
        kind=ping.kind,
        received_at=ping.received_at,
        body=ping.body,
        duration_ms=ping.duration_ms,
        exit_code=ping.exit_code,
    )


def to_incident_response(incident: Incident) -> IncidentResponse:
    return IncidentResponse(
        id=incident.id,
        started_at=incident.started_at,
        resolved_at=incident.resolved_at,
    )


def to_month_summary(month: MonthDowntime) -> MonthSummaryResponse:
    return MonthSummaryResponse(
        starts_at=month.starts_at,
        incident_count=month.incident_count,
        downtime_seconds=month.downtime_seconds,
        uptime_percent=month.uptime_percent,
    )


def to_incidents_response(history: IncidentHistory) -> IncidentsResponse:
    return IncidentsResponse(
        current_month=to_month_summary(history.current_month),
        previous_month=to_month_summary(history.previous_month),
        incidents=[to_incident_response(incident) for incident in history.incidents],
    )


def ping_url_for(token: str) -> str:
    """Join the configured base and the token, dropping one trailing slash."""
    return f"{_ping_base()}/{token}"


def slug_ping_url_for(ping_key: str, slug: str) -> str:
    """Join the ping base, the workspace ping key, and the slug."""
    return f"{_ping_base()}/{ping_key}/{slug}"


def _ping_base() -> str:
    base = settings.ping_base_url
    if base.endswith("/"):
        base = base[:-1]
    return base


def _schedule_response(monitor: Monitor) -> IntervalScheduleResponse | CronScheduleResponse:
    if monitor.schedule_type == ScheduleType.INTERVAL.value and monitor.interval_seconds is not None:
        seconds = monitor.interval_seconds
        if seconds % _SECONDS_PER_HOUR == 0:
            return IntervalScheduleResponse(
                type="interval",
                every=seconds // _SECONDS_PER_HOUR,
                unit="hours",
            )
        return IntervalScheduleResponse(
            type="interval",
            every=seconds // _SECONDS_PER_MINUTE,
            unit="minutes",
        )
    return CronScheduleResponse(
        type="cron",
        expression=monitor.cron_expression or "",
        timezone=monitor.timezone or "",
    )
