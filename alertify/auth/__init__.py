"""Authentication rules: passwords, Google sign-in, and session tokens."""

from alertify.auth.errors import (
    EmailAlreadyExists,
    GoogleAccountConflict,
    GoogleEmailNotVerified,
    GoogleSignInFailed,
    GoogleTokenError,
    InvalidCredentials,
    InvalidToken,
)
from alertify.auth.google import GoogleClaims, verify_google_id_token
from alertify.auth.service import (
    AuthContext,
    load_user_context,
    login,
    sign_in_with_google,
    signup,
)
from alertify.auth.tokens import issue_token, read_user_id

__all__ = [
    "AuthContext",
    "EmailAlreadyExists",
    "GoogleAccountConflict",
    "GoogleClaims",
    "GoogleEmailNotVerified",
    "GoogleSignInFailed",
    "GoogleTokenError",
    "InvalidCredentials",
    "InvalidToken",
    "issue_token",
    "load_user_context",
    "login",
    "read_user_id",
    "sign_in_with_google",
    "signup",
    "verify_google_id_token",
]
