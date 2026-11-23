"""One HTML shell for alerts, reports, reminders, and account mail.

Table layout and inline CSS only. No images, web fonts, or JavaScript.
Interpolated values are escaped. The document is not logged.
"""

from html import escape

from alertify.notifications.message import ChannelMessage
from alertify.reports.format import (
    MONTHLY_TITLE,
    WEEKLY_TITLE,
    ReportedMonitor,
    downtime_word,
    format_duration,
    report_summary,
    status_label,
)

_FONT = '-apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif'
_PAGE = "#FAF9F7"
_CARD = "#FFFFFF"
_TEXT = "#1A1A1A"
_MUTED = "#5F5F5F"
_BORDER = "#E7E4DF"
_BUTTON = "#264F33"
_BUTTON_TEXT = "#FFFFFF"
_DOWN = "#C0392B"
_DOWN_BG = "#F8E4E1"
_UP = "#217646"
_UP_BG = "#E3F4E8"
_FOOTER = "This message was sent by Alerty."

_TITLES = {
    "weekly": WEEKLY_TITLE,
    "monthly": MONTHLY_TITLE,
}

_STATUS_COLOR = {
    "Down": _DOWN,
    "Up": _UP,
}


def render_alert_html(message: ChannelMessage) -> str:
    """The alert card. A status word, the facts, and one link when it exists."""
    if message.kind == "down":
        preheader = f"Missed its ping at {message.occurred_stamp}"
        pill = _pill("Down", _DOWN, _DOWN_BG)
    elif message.down_for:
        preheader = f"Back up after {message.down_for}"
        pill = _pill("Recovered", _UP, _UP_BG)
    else:
        preheader = f"Back up at {message.occurred_stamp}"
        pill = _pill("Recovered", _UP, _UP_BG)
    parts = [pill, _heading(message.monitor_name or message.subject)]
    if message.project_name:
        parts.append(_line(f"Project: {message.project_name}"))
    if message.occurred_stamp:
        parts.append(_line(f"Time: {message.occurred_stamp}"))
    if message.kind == "recovered" and message.down_for:
        parts.append(_line(f"Down for: {message.down_for}"))
    if message.description:
        parts.append(_line(f"Runbook: {message.description}"))
    if message.body:
        parts.append(_muted("Last ping:"))
        parts.append(_pre(message.body))
    if message.monitor_url:
        parts.append(_button("Open monitor", message.monitor_url))
    return _document(preheader, "".join(parts))


def render_report_html(
    cadence: str,
    groups: list[tuple[str, list[ReportedMonitor]]],
) -> str:
    """The report card. The preheader is the summary line."""
    title = _TITLES.get(cadence)
    if title is None:
        raise ValueError("report cadence cannot be rendered")
    summary = report_summary(groups)
    parts = [_heading(title), _muted(summary)]
    for name, monitors in groups:
        parts.append(_subheading(name))
        rows = "".join(_report_row(monitor) for monitor in monitors)
        parts.append(
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="margin:0 0 16px;">{rows}</table>'
        )
    return _document(summary, "".join(parts))


def render_reminder_html(
    subject: str,
    monitors: list[tuple[str, str, int]],
) -> str:
    """The reminder card. The preheader is the first monitor line."""
    lines = [_monitor_line(name, project, seconds) for name, project, seconds in monitors]
    parts = [_heading(subject)]
    rows = []
    for name, project, seconds in monitors:
        rows.append(
            "<tr>"
            f'<td style="{_cell()}">{escape(name)}</td>'
            f'<td style="{_cell()}">{escape(project)}</td>'
            f'<td style="{_cell()}">{escape(format_duration(seconds))}</td>'
            "</tr>"
        )
    parts.append(
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0">'
        + "".join(rows)
        + "</table>"
    )
    preheader = lines[0] if lines else subject
    return _document(preheader, "".join(parts))


def render_code_html(
    *,
    heading: str,
    sentence: str,
    code: str,
    preheader: str,
) -> str:
    """Account mail that shows a code. The code is escaped. There is no link."""
    inner = _heading(heading) + _line(sentence) + _code_block(code)
    return _document(preheader, inner)


def render_link_html(
    *,
    heading: str,
    sentence: str,
    button: str,
    link: str,
    preheader: str,
) -> str:
    """Account mail. The button and the raw link use the same URL."""
    inner = _heading(heading) + _line(sentence) + _button(button, link)
    return _document(preheader, inner)


def _document(preheader: str, inner: str) -> str:
    hidden = "display:none;max-height:0;overflow:hidden;"
    spacer = "&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;"
    return (
        "<!DOCTYPE html>"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Alerty</title></head>"
        f'<body style="margin:0;padding:0;background:{_PAGE};">'
        f'<div style="{hidden}">{escape(preheader)}</div>'
        f'<div style="{hidden}">{spacer}</div>'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:{_PAGE};">'
        '<tr><td align="left" style="padding:24px 16px;">'
        '<table role="presentation" width="560" cellpadding="0" cellspacing="0" '
        'style="width:100%;max-width:560px;">'
        "<tr><td "
        f'style="padding:0 0 16px;font-family:{_FONT};font-size:18px;line-height:24px;'
        f'font-weight:600;color:{_TEXT};">Alerty</td></tr>'
        "<tr><td "
        f'style="background:{_CARD};border:1px solid {_BORDER};padding:24px;'
        f"font-family:{_FONT};font-size:15px;line-height:22px;color:{_TEXT};"
        'text-align:left;">'
        f"{inner}</td></tr>"
        "<tr><td "
        f'style="padding:16px 0 0;font-family:{_FONT};font-size:13px;line-height:18px;'
        f'color:{_MUTED};">{_FOOTER}</td></tr>'
        "</table></td></tr></table></body></html>"
    )


def _heading(text: str) -> str:
    return (
        f'<h1 style="margin:0 0 12px;font-family:{_FONT};font-size:20px;line-height:28px;'
        f'font-weight:600;color:{_TEXT};">{escape(text)}</h1>'
    )


def _subheading(text: str) -> str:
    return (
        f'<h2 style="margin:16px 0 8px;font-family:{_FONT};font-size:16px;line-height:22px;'
        f'font-weight:600;color:{_TEXT};">{escape(text)}</h2>'
    )


def _code_block(code: str) -> str:
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" style="margin:16px 0 0;">'
        "<tr><td "
        f'style="font-family:{_FONT};font-size:28px;line-height:36px;font-weight:600;'
        f'letter-spacing:6px;color:{_TEXT};">{escape(code)}</td></tr></table>'
    )


def _line(text: str) -> str:
    return (
        f'<p style="margin:0 0 8px;font-family:{_FONT};font-size:15px;line-height:22px;'
        f'color:{_TEXT};">{escape(text)}</p>'
    )


def _muted(text: str) -> str:
    return (
        f'<p style="margin:12px 0 8px;font-family:{_FONT};font-size:13px;line-height:18px;'
        f'color:{_MUTED};">{escape(text)}</p>'
    )


def _pre(text: str) -> str:
    return (
        "<pre "
        f'style="margin:0 0 8px;padding:12px;background:{_PAGE};border:1px solid {_BORDER};'
        f"font-family:{_FONT};font-size:13px;line-height:18px;color:{_TEXT};"
        'white-space:pre-wrap;overflow-wrap:anywhere;">'
        f"{escape(text)}</pre>"
    )


def _pill(label: str, color: str, background: str) -> str:
    return (
        '<p style="margin:0 0 12px;">'
        f'<span style="display:inline-block;background:{background};color:{color};'
        f"font-family:{_FONT};font-size:13px;line-height:18px;font-weight:600;"
        f'padding:4px 8px;">{escape(label)}</span></p>'
    )


def _button(label: str, url: str) -> str:
    safe = escape(url, quote=True)
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" style="margin:16px 0 0;">'
        "<tr><td "
        f'style="background:{_BUTTON};">'
        f'<a href="{safe}" style="display:inline-block;background:{_BUTTON};color:{_BUTTON_TEXT};'
        f"font-family:{_FONT};font-size:14px;line-height:20px;font-weight:600;"
        f'text-decoration:none;padding:10px 16px;">{escape(label)}</a>'
        "</td></tr></table>"
        f'<p style="margin:8px 0 0;font-family:{_FONT};font-size:13px;line-height:18px;'
        f'color:{_MUTED};word-break:break-all;">{safe}</p>'
    )


def _report_row(monitor: ReportedMonitor) -> str:
    label = status_label(monitor.status)
    color = _STATUS_COLOR.get(label, _MUTED)
    current = (
        f"this month {monitor.current_count} {downtime_word(monitor.current_count)}, "
        f"{format_duration(monitor.current_seconds)}"
    )
    previous = (
        f"last month {monitor.previous_count} {downtime_word(monitor.previous_count)}, "
        f"{format_duration(monitor.previous_seconds)}"
    )
    return (
        "<tr>"
        f'<td style="{_cell()}">{escape(monitor.name)}</td>'
        f'<td style="{_cell()}color:{color};">{escape(label)}</td>'
        f'<td style="{_cell()}">{escape(current)}</td>'
        f'<td style="{_cell()}">{escape(previous)}</td>'
        "</tr>"
    )


def _monitor_line(name: str, project: str, seconds: int) -> str:
    return f"{name} \u2014 {project} \u2014 {format_duration(seconds)}"


def _cell() -> str:
    return (
        f"padding:6px 8px 6px 0;font-family:{_FONT};font-size:14px;line-height:20px;"
        f"color:{_TEXT};vertical-align:top;"
    )
