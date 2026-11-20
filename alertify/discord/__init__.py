"""Discord bot connect, guild listing, and channel config."""

from alertify.discord.client import DiscordClient, default_discord_client
from alertify.discord.errors import (
    DiscordInstallNotFound,
    DiscordNotConfigured,
    DiscordNotInServer,
    DiscordUnavailable,
)
from alertify.discord.service import (
    clear_application_id_cache,
    connect_url,
    joined_guild_name,
    list_installs,
    list_text_channels,
    resolve_stored_config,
    upsert_install,
)
from alertify.discord.state import DiscordOAuthState, read_discord_state, sign_discord_state

__all__ = [
    "DiscordClient",
    "DiscordInstallNotFound",
    "DiscordNotConfigured",
    "DiscordNotInServer",
    "DiscordOAuthState",
    "DiscordUnavailable",
    "clear_application_id_cache",
    "connect_url",
    "default_discord_client",
    "joined_guild_name",
    "list_installs",
    "list_text_channels",
    "read_discord_state",
    "resolve_stored_config",
    "sign_discord_state",
    "upsert_install",
]
