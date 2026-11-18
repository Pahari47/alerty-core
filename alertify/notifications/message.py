"""The alert text every channel sends. It carries no destination config."""

import uuid
from datetime import datetime, timezone
from typing import Protocol

from alertify.db.models.enums import EventType
from alertify.notifications.errors import DeliveryError


class ChannelMessage(Protocol):
    """What a channel sender reads. The text carries no destination secret."""

    @property
    def subject(self) -> str: ...

    @property
    def text(self) -> str: ...

    @property
    def kind(self) -> str:
        """``down``, ``recovered``, or ``test``."""
        ...

    @property
    def dedup_key(self) -> str | None:
        """Monitor id for an alert. ``None`` on a test send."""
        ...

    def webhook_body(self) -> dict[str, str]: ...


class AlertMessage:
    """One monitor.down or monitor.recovered alert."""

    def __init__(
        self,
        *,
        monitor_name: str,
        event_type: str,
        occurred_at: datetime,
        monitor_id: uuid.UUID,
        workspace_id: uuid.UUID,
        body: str | None = None,
        description: str | None = None,
    ) -> None:
        self.monitor_name = monitor_name
        self.event_type = event_type
        self.occurred_at = occurred_at
        self.monitor_id = monitor_id
        self.workspace_id = workspace_id
        # Empty is the same as a missing value. Neither text is logged.
        self.body = body if body else None
        self.description = description if description else None

    @property
    def sentence(self) -> str:
        if self.event_type == EventType.MONITOR_DOWN.value:
            return f"{self.monitor_name} is down."
        if self.event_type == EventType.MONITOR_RECOVERED.value:
            return f"{self.monitor_name} has recovered."
        raise DeliveryError("Unsupported event type", retryable=False)

    @property
    def subject(self) -> str:
        return self.sentence

    @property
    def kind(self) -> str:
        """``down`` or ``recovered``, from the event type."""
        if self.event_type == EventType.MONITOR_DOWN.value:
            return "down"
        if self.event_type == EventType.MONITOR_RECOVERED.value:
            return "recovered"
        raise DeliveryError("Unsupported event type", retryable=False)

    @property
    def dedup_key(self) -> str:
        """The monitor id, so a repeat trigger collapses on the same incident."""
        return str(self.monitor_id)

    @property
    def text(self) -> str:
        """Sentence plus the UTC time, for email, Slack, Telegram, Discord, ntfy, PagerDuty, Microsoft Teams, and Apprise.

        A runbook line follows when a description was stored. A stored body
        follows after a blank line. Neither value is logged.
        """
        line = f"{self.sentence} {self.occurred_stamp}"
        if self.description is not None:
            line = f"{line}\nRunbook: {self.description}"
        if self.body is None:
            return line
        return f"{line}\n\n{self.body}"

    @property
    def occurred_stamp(self) -> str:
        return self.occurred_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    def webhook_body(self) -> dict[str, str]:
        payload = {
            "event": self.event_type,
            "monitor_id": str(self.monitor_id),
            "monitor_name": self.monitor_name,
            "occurred_at": self.occurred_at.astimezone(timezone.utc).isoformat(),
            "workspace_id": str(self.workspace_id),
        }
        if self.body is not None:
            payload["body"] = self.body
        if self.description is not None:
            payload["description"] = self.description
        return payload
