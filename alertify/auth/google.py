"""Verify a Google ID token. Tests replace ``verify_google_id_token``."""

import contextvars
import socket
from dataclasses import dataclass

from google.auth.exceptions import GoogleAuthError
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from jwt import PyJWTError

from alertify.auth.errors import GoogleTokenError

# Certificate fetch. IPv6 to www.googleapis.com can sit in SYN_SENT on this
# network, and the resolver tries that address first. Sign-in then stays on
# "Signing in with Google" until the attempt gives up. Ask for IPv4 only
# while this lookup runs.
_CERT_TIMEOUT_SECONDS = 10
_ipv4_only: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "alertify_google_ipv4",
    default=False,
)
_original_getaddrinfo = socket.getaddrinfo


def _getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if _ipv4_only.get():
        family = socket.AF_INET
    return _original_getaddrinfo(host, port, family, type, proto, flags)


if not getattr(socket.getaddrinfo, "_alertify_ipv4", False):
    _getaddrinfo._alertify_ipv4 = True  # type: ignore[attr-defined]
    socket.getaddrinfo = _getaddrinfo


class _CertRequest(google_requests.Request):
    def __call__(
        self,
        url,
        method="GET",
        body=None,
        headers=None,
        timeout=_CERT_TIMEOUT_SECONDS,
        **kwargs,
    ):
        return super().__call__(
            url,
            method=method,
            body=body,
            headers=headers,
            timeout=timeout,
            **kwargs,
        )


_cert_request = _CertRequest()

# Google issues the https issuer. The host-only value is the other one its
# own verifier accepts. Anything else is rejected.
_GOOGLE_ISSUERS = frozenset({"accounts.google.com", "https://accounts.google.com"})


@dataclass(frozen=True)
class GoogleClaims:
    """Fields taken from an already-verified Google ID token."""

    sub: str | None
    email: str | None
    email_verified: bool
    name: str | None = None
    picture: str | None = None


def verify_google_id_token(credential: str, client_id: str) -> GoogleClaims:
    """Verify ``credential`` against ``client_id``. Raises ``GoogleTokenError``."""
    ipv4 = _ipv4_only.set(True)
    try:
        try:
            verified = id_token.verify_oauth2_token(
                credential,
                _cert_request,
                audience=client_id,
            )
        except (ValueError, GoogleAuthError, PyJWTError) as exc:
            raise GoogleTokenError from exc
    finally:
        _ipv4_only.reset(ipv4)

    issuer = verified.get("iss")
    if issuer not in _GOOGLE_ISSUERS or not _audience_matches(verified.get("aud"), client_id):
        raise GoogleTokenError
    sub = verified.get("sub")
    email = verified.get("email")
    name = verified.get("name")
    picture = verified.get("picture")
    return GoogleClaims(
        sub=sub if isinstance(sub, str) else None,
        email=email if isinstance(email, str) else None,
        email_verified=verified.get("email_verified") is True,
        name=name if isinstance(name, str) else None,
        picture=picture if isinstance(picture, str) else None,
    )


def _audience_matches(audience: object, client_id: str) -> bool:
    if isinstance(audience, str):
        return audience == client_id
    if isinstance(audience, (list, tuple, set)):
        return client_id in audience
    return False
