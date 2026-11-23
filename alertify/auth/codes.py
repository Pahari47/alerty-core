"""One-time email codes.

The raw code is returned to the caller that sends the mail. Only the HMAC
is stored. This module does not log the code.
"""

import hashlib
import hmac
import secrets


def generate_email_code() -> str:
    """Six digits, including leading zeros.

    Tests replace this function. Callers must look it up on this module
    so the replacement is the function that runs.
    """
    return f"{secrets.randbelow(1_000_000):06d}"


def email_code_hmac(code: str, *, secret: str) -> str:
    """HMAC-SHA256 hex of the code. The code is not logged."""
    return hmac.new(
        secret.encode("utf-8"),
        code.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def email_code_matches(stored: str | None, code: str, *, secret: str) -> bool:
    """Constant-time compare. A missing or wrong-length hash does not match."""
    candidate = email_code_hmac(code, secret=secret)
    if not isinstance(stored, str) or len(stored) != len(candidate):
        hmac.compare_digest(candidate, candidate)
        return False
    return hmac.compare_digest(stored, candidate)
