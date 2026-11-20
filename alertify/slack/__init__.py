"""Slack incoming-webhook connect and channel config."""

from alertify.slack.client import SlackClient, default_slack_client
from alertify.slack.errors import SlackConnectFailed, SlackNotConfigured
from alertify.slack.service import (
    accept_callback,
    connect_url,
    list_installs,
    resolve_stored_config,
    upsert_install,
)
from alertify.slack.state import SlackOAuthState, read_slack_state, sign_slack_state

__all__ = [
    "SlackClient",
    "SlackConnectFailed",
    "SlackNotConfigured",
    "SlackOAuthState",
    "accept_callback",
    "connect_url",
    "default_slack_client",
    "list_installs",
    "read_slack_state",
    "resolve_stored_config",
    "sign_slack_state",
    "upsert_install",
]
