"""Validate the exit-code segment on a ping URL.

The ingest process calls this after the rate limit and before ``rid`` and the
token lookup. A rejected value must not read a monitor or insert a ping.
"""

import re

from alertify.pings.errors import InvalidExitCode

# Unsigned decimal. A sign, a decimal point, and any other character are rejected.
_DIGITS = re.compile(r"^[0-9]+$")
# Long enough for the documented leading zeros (00, 007). A longer digit
# string is rejected before int() so a huge segment cannot be stored.
_MAX_DIGITS = 10


def parse_exit_code(segment: str) -> int:
    """Return an exit code from 0 through 255.

    ``0`` and ``00`` are 0. ``007`` is 7. An empty segment, a sign, a
    non-integer, a value above 255, and a digit string longer than 10
    characters raise ``InvalidExitCode``.
    """
    if (
        not isinstance(segment, str)
        or len(segment) > _MAX_DIGITS
        or _DIGITS.fullmatch(segment) is None
    ):
        raise InvalidExitCode
    value = int(segment)
    if value > 255:
        raise InvalidExitCode
    return value
