"""Verify a Google ID token. Tests replace ``verify_google_id_token``."""

from dataclasses import dataclass

from google.auth.exceptions import GoogleAuthError
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from jwt import PyJWTError

from alertify.auth.errors import GoogleTokenError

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
    try:
        verified = id_token.verify_oauth2_token(
            credential,
            google_requests.Request(),
            audience=client_id,
        )
    except (ValueError, GoogleAuthError, PyJWTError) as exc:
        raise GoogleTokenError from exc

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
