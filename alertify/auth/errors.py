"""Expected authentication failures. Routes map these to HTTP responses."""


class AuthError(Exception):
    """Base for failures the caller can turn into an HTTP response."""


class EmailAlreadyExists(AuthError):
    """An account with this email is already stored."""


class InvalidCredentials(AuthError):
    """The email is unknown, the password is unset, or the password does not match."""


class InvalidToken(AuthError):
    """The session token is missing claims, expired, or signed with the wrong secret."""


class GoogleTokenError(AuthError):
    """The Google ID token could not be verified."""


class GoogleEmailNotVerified(AuthError):
    """Google reported that the account email is not verified."""


class GoogleSignInFailed(AuthError):
    """The Google claims are missing an email or subject."""


class GoogleAccountConflict(AuthError):
    """This email is already linked to a different Google subject."""


class GooglePasswordRequired(AuthError):
    """A verified password account cannot be taken over by Google sign-in."""


class GoogleEmailMismatch(AuthError):
    """The Google account email is not the signed-in user's email."""


class InvalidAccountToken(AuthError):
    """An email verification or password reset token is invalid or expired."""


class InvalidEmailCode(AuthError):
    """The email code is unknown, wrong, expired, or already cleared."""


class EmailUnverified(AuthError):
    """The password matched an account that has not confirmed its email.

    ``code`` is the newly issued value for the mailer. It is not part of the
    exception text, and it is not logged.
    """

    def __init__(self, *, code: str, recipient: str) -> None:
        super().__init__("Enter the code sent to your email")
        self.code = code
        self.recipient = recipient

    def __repr__(self) -> str:
        return "EmailUnverified()"
