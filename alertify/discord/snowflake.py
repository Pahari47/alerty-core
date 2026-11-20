"""Discord snowflakes are decimal strings of 17 to 20 digits."""

import re

_SNOWFLAKE = re.compile(r"[0-9]{17,20}")


def is_snowflake(value: object) -> bool:
    return isinstance(value, str) and _SNOWFLAKE.fullmatch(value) is not None
