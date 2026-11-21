"""Redact monitor ids and ping tokens from the API access log.

Uvicorn logs the request target as the third ``%s`` argument. A path
``/v1/monitors/{segment}`` and anything under it is logged as
``/v1/monitors/:id``. The raw segment is not written.
"""

import logging
import re

_MONITOR = re.compile(r"^/v1/monitors/[^/?#]+")


class MonitorAccessFilter(logging.Filter):
    """Rewrite uvicorn access records before they are formatted."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            redacted = _MONITOR.sub("/v1/monitors/:id", args[2], count=1)
            if redacted != args[2]:
                record.args = (args[0], args[1], redacted, *args[3:])
        return True


def install_access_log_filter() -> None:
    """Attach the filter once to the uvicorn access logger."""
    logger = logging.getLogger("uvicorn.access")
    if any(isinstance(item, MonitorAccessFilter) for item in logger.filters):
        return
    logger.addFilter(MonitorAccessFilter())
