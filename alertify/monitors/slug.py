"""Slug text for a project ping URL.

A legal slug is 1 to 100 characters matching ``^[a-z0-9_-]+$``.
Ingest rejects anything else before it reads a row. The monitors table
checks the same pattern.
"""

import re

SLUG_MAX = 100
SLUG_PATTERN = re.compile(r"^[a-z0-9_-]+$")


def is_legal_slug(value: object) -> bool:
    """True when ``value`` can be stored as a monitor slug."""
    return (
        isinstance(value, str)
        and len(value) <= SLUG_MAX
        and SLUG_PATTERN.fullmatch(value) is not None
    )
