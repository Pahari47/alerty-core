"""Heartbeat ping recording."""

from alertify.pings.errors import PingNotFound
from alertify.pings.service import record_ping

__all__ = [
    "PingNotFound",
    "record_ping",
]
