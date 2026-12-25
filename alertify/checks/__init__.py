"""Due checks. Heartbeat is the only check type."""

from alertify.checks.heartbeat import mark_if_due, mark_one_overdue

__all__ = ["mark_if_due", "mark_one_overdue"]
