"""Plain-text workspace report. The subject is the first body line."""

from dataclasses import dataclass

from alertify.db.models.enums import MonitorStatus, ReportCadence

WEEKLY_TITLE = "Alerty weekly report"
MONTHLY_TITLE = "Alerty monthly report"
UNGROUPED = "Ungrouped"

_TITLES = {
    ReportCadence.WEEKLY.value: WEEKLY_TITLE,
    ReportCadence.MONTHLY.value: MONTHLY_TITLE,
}

_STATUS_LABELS = {
    MonitorStatus.NEW.value: "New",
    MonitorStatus.UP.value: "Up",
    MonitorStatus.DOWN.value: "Down",
    MonitorStatus.PAUSED.value: "Paused",
}


@dataclass(frozen=True)
class ReportedMonitor:
    name: str
    status: str
    current_count: int
    current_seconds: int
    previous_count: int
    previous_seconds: int


def format_duration(seconds: int) -> str:
    """Format a non-negative whole-second duration.

    ``0`` is ``0s``. Under a minute is ``{n}s``. Under an hour is ``{m}m {s}s``,
    including a zero second part. An hour or more drops leftover seconds and
    omits a zero minute part.
    """
    if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds < 0:
        raise ValueError("duration must be a non-negative whole number of seconds")
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        minutes, remainder = divmod(seconds, 60)
        return f"{minutes}m {remainder}s"
    hours, leftover = divmod(seconds, 3600)
    minutes = leftover // 60
    if minutes == 0:
        return f"{hours}h"
    return f"{hours}h {minutes}m"


def downtime_word(count: int) -> str:
    """``downtime`` for 1. ``downtimes`` for 0 and for every count above 1."""
    if count == 1:
        return "downtime"
    return "downtimes"


def status_label(status: str) -> str:
    """The word shown for a monitor status. Unknown statuses cannot be rendered."""
    label = _STATUS_LABELS.get(status)
    if label is None:
        raise ValueError("monitor status is not reportable")
    return label


def report_summary(groups: list[tuple[str, list[ReportedMonitor]]]) -> str:
    """``{n} monitor`` or ``{n} monitors``, then down count and downtime.

    Down means status ``down``. Downtime is the sum of ``current_seconds``.
    One monitor uses the singular. Zero and every larger count use the plural.
    """
    monitors = [monitor for _name, rows in groups for monitor in rows]
    down = sum(1 for monitor in monitors if monitor.status == MonitorStatus.DOWN.value)
    seconds = sum(monitor.current_seconds for monitor in monitors)
    word = "monitor" if len(monitors) == 1 else "monitors"
    return f"{len(monitors)} {word}. {down} down. Downtime {format_duration(seconds)}."


def monitor_line(monitor: ReportedMonitor) -> str:
    """One monitor line. The separator is an em dash surrounded by spaces."""
    status = status_label(monitor.status)
    current = (
        f"this month {monitor.current_count} {downtime_word(monitor.current_count)}, "
        f"{format_duration(monitor.current_seconds)}"
    )
    previous = (
        f"last month {monitor.previous_count} {downtime_word(monitor.previous_count)}, "
        f"{format_duration(monitor.previous_seconds)}"
    )
    return f"{monitor.name} \u2014 {status} \u2014 {current} \u2014 {previous}"


def render_report(
    cadence: str,
    groups: list[tuple[str, list[ReportedMonitor]]],
) -> tuple[str, str]:
    """Return ``(subject, body)``. The body ends with a single newline.

    The summary line follows the title, then a blank line. A blank line
    separates groups. There is no extra blank line after the last monitor.
    """
    title = _TITLES.get(cadence)
    if title is None:
        raise ValueError("report cadence cannot be rendered")
    lines = [title, report_summary(groups), ""]
    for index, (name, monitors) in enumerate(groups):
        if index:
            lines.append("")
        lines.append(name)
        lines.extend(monitor_line(monitor) for monitor in monitors)
    return title, "\n".join(lines) + "\n"
