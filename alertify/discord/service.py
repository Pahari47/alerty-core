"""Discord installs and the bot channel config.

Functions flush and do not commit. The route owns the transaction. This
module does not log the bot token, OAuth code, or state.
"""

import uuid
from datetime import datetime, timezone
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.config import settings
from alertify.db.models.discord import DiscordInstall
from alertify.discord.client import DiscordClient, DiscordHttpResult
from alertify.discord.errors import (
    DiscordInstallNotFound,
    DiscordNotConfigured,
    DiscordNotInServer,
    DiscordUnavailable,
)
from alertify.discord.snowflake import is_snowflake
from alertify.discord.state import sign_discord_state
from alertify.notifications.channels.discord import stored_config
from alertify.notifications.errors import DeliveryError

_AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
_PERMISSIONS = "19456"
_GONE = frozenset({401, 403, 404})
_TEXT_CHANNEL_TYPES = frozenset({0, 5})

# Process cache of the application id looked up from Discord. A configured
# client id is used as-is and is not cached here.
_application_id: str | None = None


def clear_application_id_cache() -> None:
    """Drop the cached application id. Tests call this between cases."""
    global _application_id
    _application_id = None


async def connect_url(
    *,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    client: DiscordClient,
) -> str:
    """Authorize URL for this user and workspace. The state is not a session."""
    client_id = await resolve_application_id(client)
    state = sign_discord_state(
        workspace_id=workspace_id,
        user_id=user_id,
        secret=settings.auth_secret,
    )
    query = urlencode(
        (
            ("client_id", client_id),
            ("permissions", _PERMISSIONS),
            ("integration_type", "0"),
            ("scope", "bot"),
            ("response_type", "code"),
            ("redirect_uri", settings.discord_redirect_uri),
            ("state", state),
        )
    )
    return f"{_AUTHORIZE_URL}?{query}"


async def resolve_application_id(client: DiscordClient) -> str:
    """The configured application id, or the one Discord returns for this bot.

    A missing token, or a lookup that does not return an id, is not configured.
    A successful lookup is cached for the process.
    """
    if not settings.discord_token:
        raise DiscordNotConfigured
    if settings.discord_client_id:
        return settings.discord_client_id
    global _application_id
    if _application_id:
        return _application_id
    result = await client.get(
        "/oauth2/applications/@me",
        token=settings.discord_token,
    )
    app_id = _application_id_from(result.body) if result.status_code == 200 else None
    if not app_id:
        raise DiscordNotConfigured
    _application_id = app_id
    return app_id


async def upsert_install(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    guild_id: str,
    guild_name: str,
) -> DiscordInstall:
    """Insert the guild, or update its name and ``updated_at`` when it exists."""
    row = await get_install(session, workspace_id, guild_id)
    if row is not None:
        row.guild_name = guild_name
        row.updated_at = datetime.now(timezone.utc)
        await session.flush()
        return row
    row = DiscordInstall(
        workspace_id=workspace_id,
        guild_id=guild_id,
        guild_name=guild_name,
    )
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError:
        existing = await get_install(session, workspace_id, guild_id)
        if existing is None:
            raise
        existing.guild_name = guild_name
        existing.updated_at = datetime.now(timezone.utc)
        await session.flush()
        return existing
    return row


async def list_installs(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> list[DiscordInstall]:
    """This workspace's installs, by name then guild id."""
    statement = (
        select(DiscordInstall)
        .where(DiscordInstall.workspace_id == workspace_id)
        .order_by(DiscordInstall.guild_name.asc(), DiscordInstall.guild_id.asc())
    )
    return list(await session.scalars(statement))


async def get_install(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    guild_id: str,
) -> DiscordInstall | None:
    """The install in this workspace, or None. Other workspaces are invisible."""
    return await session.scalar(
        select(DiscordInstall).where(
            DiscordInstall.workspace_id == workspace_id,
            DiscordInstall.guild_id == guild_id,
        )
    )


async def joined_guild_name(client: DiscordClient, guild_id: str) -> str:
    """The trimmed guild name when the bot can see the guild.

    401, 403, and 404 mean the bot is gone. Any other failure, including a
    200 without a usable name, is unavailable. Redirects are not followed.
    """
    result = await _bot_get(client, f"/guilds/{guild_id}")
    name = guild_name_from(result.body)
    if name is None:
        raise DiscordUnavailable
    return name


async def list_text_channels(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    guild_id: str,
    client: DiscordClient,
) -> list[dict[str, str]]:
    """Text and announcement channels for an installed guild.

    An unknown guild, including one that is not a snowflake, raises
    ``DiscordInstallNotFound`` and does not call Discord.
    """
    if not is_snowflake(guild_id) or await get_install(session, workspace_id, guild_id) is None:
        raise DiscordInstallNotFound
    result = await _bot_get(client, f"/guilds/{guild_id}/channels")
    return text_channels(result.body)


async def resolve_stored_config(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    config: object,
    client: DiscordClient,
) -> dict[str, str]:
    """Config to save for a discord channel.

    A body with only a webhook URL stays the legacy webhook. A body with a
    guild id and a channel id stores names from Discord. Sending a webhook
    URL together with either id stores nothing.
    """
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    has_webhook = _sent(config, "webhook_url")
    has_guild = _sent(config, "guild_id")
    has_channel = _sent(config, "channel_id")
    if has_webhook and (has_guild or has_channel):
        raise DeliveryError("Invalid channel config", retryable=False)
    if has_webhook:
        return stored_config(config)
    raw_guild = config.get("guild_id")
    raw_channel = config.get("channel_id")
    if (
        not isinstance(raw_guild, str)
        or not isinstance(raw_channel, str)
        or not is_snowflake(raw_guild)
        or not is_snowflake(raw_channel)
    ):
        raise DeliveryError("Invalid channel config", retryable=False)
    guild_id = raw_guild
    channel_id = raw_channel
    install = await get_install(session, workspace_id, guild_id)
    if install is None:
        raise DeliveryError("Invalid channel config", retryable=False)
    guild_name = await joined_guild_name(client, guild_id)
    channels = text_channels((await _bot_get(client, f"/guilds/{guild_id}/channels")).body)
    channel_name = next(
        (row["name"] for row in channels if row["id"] == channel_id),
        None,
    )
    if channel_name is None:
        raise DeliveryError("Invalid channel config", retryable=False)
    install.guild_name = guild_name
    install.updated_at = datetime.now(timezone.utc)
    await session.flush()
    return {
        "guild_id": guild_id,
        "guild_name": guild_name,
        "channel_id": channel_id,
        "channel_name": channel_name,
    }


def guild_name_from(body: object) -> str | None:
    """Trimmed guild name, at most 100 characters, or None when it is unusable."""
    if not isinstance(body, dict):
        return None
    return _clip_name(body.get("name"))


def text_channels(body: object) -> list[dict[str, str]]:
    """Type 0 and type 5 channels, ordered by position, name, then id."""
    if not isinstance(body, list):
        raise DiscordUnavailable
    rows: list[tuple[int, str, str]] = []
    for item in body:
        parsed = _text_channel(item)
        if parsed is not None:
            rows.append(parsed)
    rows.sort(key=lambda row: (row[0], row[1], row[2]))
    return [{"id": channel_id, "name": name} for _position, name, channel_id in rows]


async def _bot_get(client: DiscordClient, path: str) -> DiscordHttpResult:
    if not settings.discord_token:
        raise DiscordNotConfigured
    result = await client.get(path, token=settings.discord_token)
    if result.status_code in _GONE:
        raise DiscordNotInServer
    if result.status_code != 200:
        raise DiscordUnavailable
    return result


def _text_channel(item: object) -> tuple[int, str, str] | None:
    if not isinstance(item, dict) or item.get("type") not in _TEXT_CHANNEL_TYPES:
        return None
    channel_id = item.get("id")
    if not is_snowflake(channel_id):
        return None
    name = item.get("name")
    if not isinstance(name, str):
        return None
    cleaned = name.strip()
    if not cleaned:
        return None
    return (_position(item.get("position")), cleaned, channel_id)


def _position(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _clip_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()[:100].strip()
    if not cleaned:
        return None
    return cleaned


def _application_id_from(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    value = body.get("id")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _sent(config: dict[str, object], key: str) -> bool:
    """True when the client sent a non-blank value for ``key``."""
    if key not in config:
        return False
    value = config[key]
    if value is None:
        return False
    if isinstance(value, str) and not value.strip():
        return False
    return True
