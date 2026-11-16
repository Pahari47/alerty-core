"""Plain-text down reminder. The subject is the first body line."""

from alertify.reports.format import format_duration

TITLE = "Alertify down reminder"


def render_reminder(monitors: list[tuple[str, str, int]]) -> tuple[str, str]:
    """Return ``(subject, body)`` for monitors already in display order.

    Each item is ``(name, project or Ungrouped, whole seconds)``. A blank
    line follows the title. There is no extra blank line after the last
    monitor. The body ends with one newline. The separator is an em dash
    surrounded by spaces.
    """
    if not monitors:
        raise ValueError("reminder requires a monitor")
    lines = [TITLE, ""]
    for name, project, seconds in monitors:
        lines.append(f"{name} \u2014 {project} \u2014 {format_duration(seconds)}")
    return TITLE, "\n".join(lines) + "\n"
