"""Dashboard feedback. One row per submitted message. No list route."""

from alertify.feedback.errors import InvalidFeedback
from alertify.feedback.service import create_feedback

__all__ = [
    "InvalidFeedback",
    "create_feedback",
]
