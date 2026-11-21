"""Verification and password-reset mail.

The link is sent only when SMTP is configured. A send failure is swallowed
by the caller. The token is not logged.
"""

import uuid
from urllib.parse import quote

from alertify.auth.tokens import issue_email_verify_token, issue_password_reset_token
from alertify.config import settings
from alertify.notifications.transport import default_transport


def smtp_configured() -> bool:
    """True when the process has a host and a from-address."""
    return bool(settings.smtp_host.strip() and settings.smtp_from.strip())


async def send_verification_email(*, user_id: uuid.UUID, recipient: str) -> None:
    """Send the verify link. Does nothing when SMTP is not configured.

    A transport error is raised to the caller, which still returns success
    for signup.
    """
    if not smtp_configured():
        return
    token = issue_email_verify_token(user_id=user_id, secret=settings.auth_secret)
    link = _link("verify", token)
    await _send(
        recipient=recipient,
        subject="Verify your Alerty email",
        body=(
            "Verify your email address by opening this link. "
            "It stays valid for 24 hours.\n\n"
            f"{link}\n"
        ),
    )


async def send_password_reset_email(*, user_id: uuid.UUID, recipient: str) -> None:
    """Send the reset link. Does nothing when SMTP is not configured."""
    if not smtp_configured():
        return
    token = issue_password_reset_token(user_id=user_id, secret=settings.auth_secret)
    link = _link("reset", token)
    await _send(
        recipient=recipient,
        subject="Reset your Alerty password",
        body=(
            "Choose a new password by opening this link. "
            "It stays valid for 1 hour.\n\n"
            f"{link}\n"
        ),
    )


def _link(path: str, token: str) -> str:
    origin = settings.frontend_origin.rstrip("/")
    return f"{origin}/{path}?token={quote(token, safe='')}"


async def _send(*, recipient: str, subject: str, body: str) -> None:
    await default_transport.send_mail(
        host=settings.smtp_host,
        port=settings.smtp_port,
        username=settings.smtp_username,
        password=settings.smtp_password,
        sender=settings.smtp_from,
        recipient=recipient,
        subject=subject,
        body=body,
        starttls=settings.smtp_starttls,
    )
