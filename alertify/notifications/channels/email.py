"""Email a workspace channel. SMTP settings belong to the process."""

from email_validator import EmailNotValidError, validate_email

from alertify.config import settings
from alertify.db.models.delivery import Channel
from alertify.notifications.errors import DeliveryError
from alertify.notifications.message import ChannelMessage
from alertify.notifications.transport import Transport


async def send(message: ChannelMessage, channel: Channel, transport: Transport) -> None:
    recipient = _recipient(channel.config)
    host = settings.smtp_host.strip()
    sender = settings.smtp_from.strip()
    if not host or not sender:
        raise DeliveryError("Email is not configured", retryable=False)
    await transport.send_mail(
        host=host,
        port=settings.smtp_port,
        username=settings.smtp_username,
        password=settings.smtp_password,
        sender=sender,
        recipient=recipient,
        subject=message.subject,
        body=message.text,
        html=_html(message),
        starttls=settings.smtp_starttls,
    )


def _html(message: ChannelMessage) -> str | None:
    """Rendered alert for a real down or recovery. A test stays plain text."""
    if message.kind not in ("down", "recovered"):
        return None
    # Imported here so this module can load while the HTML module is still starting.
    from alertify.notifications.mail_html import render_alert_html

    return render_alert_html(message)


def _recipient(config: object) -> str:
    if not isinstance(config, dict):
        raise DeliveryError("Invalid channel config", retryable=False)
    raw = config.get("to")
    if not isinstance(raw, str):
        raise DeliveryError("Invalid channel config", retryable=False)
    try:
        parsed = validate_email(raw, check_deliverability=False)
    except EmailNotValidError:
        raise DeliveryError("Invalid channel config", retryable=False) from None
    return parsed.normalized


def stored_config(config: object) -> dict[str, str]:
    """Email config to save. The address check is the one ``send`` uses."""
    return {"to": _recipient(config)}
