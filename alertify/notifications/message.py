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
    ) -> None:
        self.monitor_name = monitor_name
        self.event_type = event_type
        self.occurred_at = occurred_at
        self.monitor_id = monitor_id
        self.workspace_id = workspace_id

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
    def text(self) -> str:
        """Sentence plus the UTC time, for email, Slack, and Telegram."""
        return f"{self.sentence} {self.occurred_stamp}"

    @property
    def occurred_stamp(self) -> str:
        return self.occurred_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    def webhook_body(self) -> dict[str, str]:
        return {
            "event": self.event_type,
            "monitor_id": str(self.monitor_id),
            "monitor_name": self.monitor_name,
            "occurred_at": self.occurred_at.astimezone(timezone.utc).isoformat(),
            "workspace_id": str(self.workspace_id),
        }
