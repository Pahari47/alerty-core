"""Validate the optional run id on a ping URL.

The ingest process calls this before it looks up the token. A rejected value
must not read a monitor or insert a ping.
"""

import re
import uuid

from alertify.pings.errors import InvalidRid

# 8-4-4-4-12 hex only. uuid.UUID also accepts braces and a form with no hyphens.
_CANONICAL = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def parse_rid(values: list[str]) -> uuid.UUID | None:
    """Return one canonical run id, or None when ``rid`` was omitted.

    An empty value, braces, a UUID without hyphens, a repeated ``rid``,
    surrounding space, and any other string raise ``InvalidRid``. A matching
    value is returned as ``uuid.UUID``, which stringifies in canonical form.
    """
    if not values:
        return None
    if len(values) != 1 or _CANONICAL.fullmatch(values[0]) is None:
        raise InvalidRid
    return uuid.UUID(values[0])
