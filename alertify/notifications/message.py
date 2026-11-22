"""The alert text every channel sends. It carries no destination config."""

import uuid
from datetime import datetime, timezone
from typing import Protocol

from alertify.db.models.enums import EventType
from alertify.notifications.errors import DeliveryError


class ChannelMessage(Protocol):
    """What a channel sender reads. The text carries no destination secret."""

    @property
    def monitor_name(self) -> str: ...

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

    @property
    def project_name(self) -> str | None: ...

    @property
    def monitor_url(self) -> str | None: ...

    @property
    def down_for(self) -> str | None: ...

    @property
    def body(self) -> str | None: ...

    @property
    def description(self) -> str | None: ...

    @property
    def occurred_stamp(self) -> str: ...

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
        project_name: str | None = None,
        monitor_url: str | None = None,
        down_for: str | None = None,
    ) -> None:
        self.monitor_name = monitor_name
        self.event_type = event_type
        self.occurred_at = occurred_at
        self.monitor_id = monitor_id
        self.workspace_id = workspace_id
        # Empty is the same as a missing value. None of these texts are logged.
        self.body = body if body else None
        self.description = description if description else None
        self.project_name = project_name if project_name else None
        self.monitor_url = monitor_url if monitor_url else None
        self.down_for = down_for if down_for else None

    @property
    def sentence(self) -> str:
        if self.event_type == EventType.MONITOR_DOWN.value:
            return f"{self.monitor_name} is down."
        if self.event_type == EventType.MONITOR_RECOVERED.value:
            return f"{self.monitor_name} has recovered."
        raise DeliveryError("Unsupported event type", retryable=False)

    @property
    def subject(self) -> str:
        if self.event_type == EventType.MONITOR_DOWN.value:
            return f"Down: {self.monitor_name}"
        if self.event_type == EventType.MONITOR_RECOVERED.value:
            return f"Recovered: {self.monitor_name}"
        raise DeliveryError("Unsupported event type", retryable=False)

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
        """Plain text for email, ntfy, Apprise, and PagerDuty.

        The first line is the subject. Project, Down for, Runbook, the ping
        body, and the monitor link are included only when they were found.
        None of those values are logged.
        """
        lines = [self.subject]
        if self.project_name is not None:
            lines.append(f"Project: {self.project_name}")
        lines.append(f"Time: {self.occurred_stamp}")
        if self.kind == "recovered" and self.down_for is not None:
            lines.append(f"Down for: {self.down_for}")
        if self.description is not None:
            lines.append(f"Runbook: {self.description}")
        blocks = ["\n".join(lines)]
        if self.body is not None:
            blocks.append(f"Last ping:\n{self.body}")
        if self.monitor_url is not None:
            blocks.append(f"Open: {self.monitor_url}")
        return "\n\n".join(blocks)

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
        if self.project_name is not None:
            payload["project"] = self.project_name
        if self.monitor_url is not None:
            payload["url"] = self.monitor_url
        return payload
