"""Slack installs and the channel config copied from them.

Functions flush and do not commit. The route owns the transaction. This
module does not log the client secret, the OAuth code, the access token,
or the webhook URL.
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.config import settings
from alertify.db.models.slack import SlackInstall
from alertify.notifications.channels._url import require_http_url
from alertify.notifications.channels.slack import stored_config
from alertify.notifications.errors import DeliveryError
from alertify.slack.client import SlackClient
from alertify.slack.errors import SlackConnectFailed, SlackNotConfigured
from alertify.slack.state import sign_slack_state

_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
_SCOPE = "incoming-webhook"
_ID_LIMIT = 32
_TEAM_NAME_LIMIT = 255
_CHANNEL_NAME_LIMIT = 80


@dataclass(frozen=True)
class _Incoming:
    team_id: str
    team_name: str
    channel_id: str
    channel_name: str
    webhook_url: str


def connect_url(*, workspace_id: uuid.UUID, user_id: uuid.UUID) -> str:
    """Authorize URL for this user and workspace. The state is not a session."""
    if not _configured():
        raise SlackNotConfigured
    state = sign_slack_state(
        workspace_id=workspace_id,
        user_id=user_id,
        secret=settings.auth_secret,
    )
    query = urlencode(
        (
            ("client_id", settings.slack_client_id),
            ("scope", _SCOPE),
            ("redirect_uri", settings.slack_redirect_uri),
            ("state", state),
        )
    )
    return f"{_AUTHORIZE_URL}?{query}"


async def accept_callback(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    code: str,
    client: SlackClient,
) -> SlackInstall:
    """Exchange ``code`` and upsert the install. The access token is discarded.

    A missing secret, a Slack ``ok`` that is not true, or a webhook that fails
    the https check raises ``SlackConnectFailed``. The exception text has no
    secret.
    """
    if not code.strip() or not _configured():
        raise SlackConnectFailed
    result = await client.exchange(
        {
            "client_id": settings.slack_client_id,
            "client_secret": settings.slack_client_secret,
            "code": code,
            "redirect_uri": settings.slack_redirect_uri,
        }
    )
    incoming = _parse(result.body)
    if incoming is None:
        raise SlackConnectFailed
    try:
        return await upsert_install(session, workspace_id, incoming)
    except IntegrityError:
        raise SlackConnectFailed from None


async def upsert_install(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    incoming: _Incoming,
) -> SlackInstall:
    """Insert the channel, or update its names and webhook when it exists."""
    row = await get_install_by_channel(
        session,
        workspace_id,
        incoming.team_id,
        incoming.channel_id,
    )
    if row is not None:
        return await _update(session, row, incoming)
    row = SlackInstall(
        workspace_id=workspace_id,
        team_id=incoming.team_id,
        team_name=incoming.team_name,
        channel_id=incoming.channel_id,
        channel_name=incoming.channel_name,
        webhook_url=incoming.webhook_url,
    )
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError:
        existing = await get_install_by_channel(
            session,
            workspace_id,
            incoming.team_id,
            incoming.channel_id,
        )
        if existing is None:
            raise
        return await _update(session, existing, incoming)
    await session.refresh(row)
    return row


async def list_installs(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> list[SlackInstall]:
    """This workspace's installs, by team name, channel name, then id."""
    statement = (
        select(SlackInstall)
        .where(SlackInstall.workspace_id == workspace_id)
        .order_by(
            SlackInstall.team_name.asc(),
            SlackInstall.channel_name.asc(),
            SlackInstall.id.asc(),
        )
    )
    return list(await session.scalars(statement))


async def get_install(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    install_id: uuid.UUID,
) -> SlackInstall | None:
    """The install in this workspace, or None. Other workspaces are invisible."""
    return await session.scalar(
        select(SlackInstall).where(
            SlackInstall.workspace_id == workspace_id,
            SlackInstall.id == install_id,
        )
    )


async def get_install_by_channel(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    team_id: str,
    channel_id: str,
) -> SlackInstall | None:
    """The install for this team and channel in this workspace, or None."""
    return await session.scalar(
        select(SlackInstall).where(
            SlackInstall.workspace_id == workspace_id,
            SlackInstall.team_id == team_id,
            SlackInstall.channel_id == channel_id,
        )
    )


async def resolve_stored_config(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    config: object,
) -> dict[str, str]:
    """Config to save for a slack channel.

    A body with a webhook URL and no install id stays the legacy webhook and
    stores only that URL. A body with an install id copies the webhook and
    the names from this workspace's row. Sending both stores nothing.
    """
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    has_install = _sent(config, "install_id")
    has_webhook = _sent(config, "webhook_url")
    if has_install and has_webhook:
        raise DeliveryError("Invalid channel config", retryable=False)
    if has_webhook:
        return stored_config(config)
    if not has_install:
        raise DeliveryError("Invalid channel config", retryable=False)
    install_id = _install_uuid(config.get("install_id"))
    if install_id is None:
        raise DeliveryError("Invalid channel config", retryable=False)
    row = await get_install(session, workspace_id, install_id)
    if row is None:
        raise DeliveryError("Invalid channel config", retryable=False)
    return {
        "webhook_url": row.webhook_url,
        "team_id": row.team_id,
        "team_name": row.team_name,
        "channel_id": row.channel_id,
        "channel_name": row.channel_name,
    }


def _parse(body: object) -> _Incoming | None:
    """The incoming webhook Slack returned, or None when it cannot be stored.

    ``access_token`` is ignored. One leading ``#`` is removed from the channel
    name. Names are trimmed. Ids and names that fail the length checks are
    rejected.
    """
    if not isinstance(body, dict) or body.get("ok") is not True:
        return None
    team = body.get("team")
    hook = body.get("incoming_webhook")
    if not isinstance(team, dict) or not isinstance(hook, dict):
        return None
    team_id = _bounded(team.get("id"), _ID_LIMIT)
    team_name = _bounded(team.get("name"), _TEAM_NAME_LIMIT)
    channel_id = _bounded(hook.get("channel_id"), _ID_LIMIT)
    channel_name = _channel_name(hook.get("channel"))
    webhook_url = _webhook(hook.get("url"))
    if (
        team_id is None
        or team_name is None
        or channel_id is None
        or channel_name is None
        or webhook_url is None
    ):
        return None
    return _Incoming(
        team_id=team_id,
        team_name=team_name,
        channel_id=channel_id,
        channel_name=channel_name,
        webhook_url=webhook_url,
    )


def _configured() -> bool:
    return bool(settings.slack_client_id.strip()) and bool(settings.slack_client_secret.strip())


def _bounded(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > limit:
        return None
    return cleaned


def _channel_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if cleaned.startswith("#"):
        cleaned = cleaned[1:].strip()
    if not cleaned or len(cleaned) > _CHANNEL_NAME_LIMIT or cleaned.startswith("#"):
        return None
    return cleaned


def _webhook(value: object) -> str | None:
    try:
        return require_http_url(value, https_only=True)
    except DeliveryError:
        return None


def _install_uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return uuid.UUID(value.strip())
    except ValueError:
        return None


def _sent(config: Mapping[str, object], key: str) -> bool:
    """True when the client sent a non-blank value for ``key``."""
    if key not in config:
        return False
    value = config[key]
    if value is None:
        return False
    if isinstance(value, str) and not value.strip():
        return False
    return True


async def _update(
    session: AsyncSession,
    row: SlackInstall,
    incoming: _Incoming,
) -> SlackInstall:
    row.team_name = incoming.team_name
    row.channel_name = incoming.channel_name
    row.webhook_url = incoming.webhook_url
    row.updated_at = datetime.now(timezone.utc)
    await session.flush()
    return row
