"""Due checks. Heartbeat is the only check type."""

from alertify.checks.heartbeat import mark_one_overdue

__all__ = ["mark_one_overdue"]
