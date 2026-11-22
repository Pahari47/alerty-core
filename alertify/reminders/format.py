"""Plain-text down reminder. The subject is the first body line."""

from alertify.reports.format import format_duration


def render_reminder(monitors: list[tuple[str, str, int]]) -> tuple[str, str]:
    """Return ``(subject, body)`` for monitors already in display order.

    Each item is ``(name, project or Ungrouped, whole seconds)``. The subject
    counts the monitors. A blank line follows it. There is no extra blank
    line after the last monitor. The body ends with one newline. The
    separator is an em dash surrounded by spaces.
    """
    if not monitors:
        raise ValueError("reminder requires a monitor")
    subject = _subject(len(monitors))
    lines = [subject, ""]
    for name, project, seconds in monitors:
        lines.append(f"{name} \u2014 {project} \u2014 {format_duration(seconds)}")
    return subject, "\n".join(lines) + "\n"


def _subject(count: int) -> str:
    if count == 1:
        return "Still down: 1 monitor"
    return f"Still down: {count} monitors"
