"""Verification and password-reset mail.

The link is sent only when SMTP is configured. A send failure is swallowed
by the caller. The token is not logged.
"""

import uuid
from urllib.parse import quote

from alertify.auth.tokens import issue_email_verify_token, issue_password_reset_token
from alertify.config import settings
from alertify.notifications.mail_html import render_code_html, render_link_html
from alertify.notifications.transport import default_transport


def smtp_configured() -> bool:
    """True when the process has a host and a from-address."""
    return bool(settings.smtp_host.strip() and settings.smtp_from.strip())


async def send_signup_code_email(*, recipient: str, code: str) -> None:
    """Send the six-digit code. Does nothing when SMTP is not configured.

    A transport error is raised to the caller. The code is not logged.
    """
    if not smtp_configured():
        return
    sentence = "Enter this code to verify your email. It stays valid for 15 minutes."
    await _send(
        recipient=recipient,
        subject="Your Alerty code",
        body=f"{sentence}\n\n{code}\n",
        html=render_code_html(
            heading="Your Alerty code",
            sentence=sentence,
            code=code,
            preheader="This code is valid for 15 minutes.",
        ),
    )


async def send_verification_email(*, user_id: uuid.UUID, recipient: str) -> None:
    """Send the verify link. Does nothing when SMTP is not configured.

    A transport error is raised to the caller, which still returns success
    for signup.
    """
    if not smtp_configured():
        return
    token = issue_email_verify_token(user_id=user_id, secret=settings.auth_secret)
    link = _link("verify", token)
    sentence = "Verify your email address by opening this link. It stays valid for 24 hours."
    await _send(
        recipient=recipient,
        subject="Verify your Alerty email",
        body=f"{sentence}\n\n{link}\n",
        html=render_link_html(
            heading="Verify your Alerty email",
            sentence=sentence,
            button="Verify email",
            link=link,
            preheader="This link is valid for 24 hours.",
        ),
    )


async def send_password_reset_email(*, user_id: uuid.UUID, recipient: str) -> None:
    """Send the reset link. Does nothing when SMTP is not configured."""
    if not smtp_configured():
        return
    token = issue_password_reset_token(user_id=user_id, secret=settings.auth_secret)
    link = _link("reset", token)
    sentence = "Choose a new password by opening this link. It stays valid for 15 minutes."
    await _send(
        recipient=recipient,
        subject="Reset your Alerty password",
        body=f"{sentence}\n\n{link}\n",
        html=render_link_html(
            heading="Reset your Alerty password",
            sentence=sentence,
            button="Choose a new password",
            link=link,
            preheader="This link is valid for 15 minutes.",
        ),
    )


def _link(path: str, token: str) -> str:
    origin = settings.frontend_origin.rstrip("/")
    return f"{origin}/{path}?token={quote(token, safe='')}"


async def _send(*, recipient: str, subject: str, body: str, html: str) -> None:
    await default_transport.send_mail(
        host=settings.smtp_host,
        port=settings.smtp_port,
        username=settings.smtp_username,
        password=settings.smtp_password,
        sender=settings.smtp_from,
        recipient=recipient,
        subject=subject,
        body=body,
        html=html,
        starttls=settings.smtp_starttls,
    )
