"""Pick a channel module from ``channel.type``."""

from alertify.db.models.delivery import Channel
from alertify.db.models.enums import ChannelType
from alertify.notifications.channels import (
    apprise,
    discord,
    email,
    msteams,
    ntfy,
    pagerduty,
    slack,
    telegram,
    webhook,
)
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import AlertMessage
from alertify.notifications.transport import Transport, default_transport

_SENDERS = {
    ChannelType.EMAIL.value: email.send,
    ChannelType.SLACK.value: slack.send,
    ChannelType.TELEGRAM.value: telegram.send,
    ChannelType.WEBHOOK.value: webhook.send,
    ChannelType.DISCORD.value: discord.send,
    ChannelType.NTFY.value: ntfy.send,
    ChannelType.PAGERDUTY.value: pagerduty.send,
    ChannelType.MSTEAMS.value: msteams.send,
    ChannelType.APPRISE.value: apprise.send,
}


async def send(message: AlertMessage, channel: Channel, transport: Transport) -> None:
    """Send ``message`` through ``channel``. Disabled and unknown types are permanent."""
    if not channel.enabled:
        raise DeliveryError("Channel is disabled", retryable=False)
    sender = _SENDERS.get(channel.type)
    if sender is None:
        raise DeliveryError("Unsupported channel type", retryable=False)
    await sender(message, channel, transport)


async def default_sender(message: AlertMessage, channel: Channel) -> None:
    """Send with the process HTTP and SMTP transport."""
    await send(message, channel, default_transport)
