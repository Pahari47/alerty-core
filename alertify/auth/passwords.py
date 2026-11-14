"""Password hashing. Argon2id via pwdlib. The raw password is never stored."""

import argon2
from pwdlib import PasswordHash
from pwdlib.exceptions import UnknownHashError
from pwdlib.hashers.argon2 import Argon2Hasher

# Type.ID is Argon2id. argon2-cffi installed on Python 3.14, so bcrypt is unused.
_HASHER = PasswordHash((Argon2Hasher(type=argon2.Type.ID),))
# Verified when the account has no hash so missing users do not return faster.
_DUMMY_HASH = _HASHER.hash("alertify-password-timing-placeholder")


def hash_password(password: str) -> str:
    return _HASHER.hash(password)


def password_matches(password: str, password_hash: str | None) -> bool:
    """Return whether ``password`` matches ``password_hash``.

    A null or unrecognized hash does not match. The dummy verification still
    runs so those cases take the same hashing work as a real comparison.
    """
    if not password_hash:
        _HASHER.verify(password, _DUMMY_HASH)
        return False
    try:
        return _HASHER.verify(password, password_hash)
    except UnknownHashError:
        return False
