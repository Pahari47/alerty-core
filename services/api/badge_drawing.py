"""Draw a public status badge. The token never appears in the picture."""

from alertify.badges.service import STATUS_DOWN, STATUS_NONE, STATUS_UP
from alertify.config import settings

_SVG_FILL = {
    STATUS_UP: "#4c1",
    STATUS_DOWN: "#e05d44",
    STATUS_NONE: "#9f9f9f",
}
_SHIELD_COLOR = {
    STATUS_UP: "brightgreen",
    STATUS_DOWN: "red",
    STATUS_NONE: "lightgrey",
}
_XML = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&apos;",
}


def badge_url_for(token: str) -> str:
    """Join the configured base and the token, with one slash and no query."""
    base = settings.badge_base_url
    if base.endswith("/"):
        base = base[:-1]
    return f"{base}/{token}"


def render_badge_svg(label: str, status: str) -> str:
    """A small two-tone badge. Green is up, red is down, gray is no monitors."""
    color = _SVG_FILL[status]
    label_width = _text_width(label)
    status_width = _text_width(status)
    total = label_width + status_width
    label_text = _xml(label)
    status_text = _xml(status)
    label_x = label_width // 2
    status_x = label_width + status_width // 2
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{total}" height="20" '
        f'role="img" aria-label="{label_text}: {status_text}">'
        f"<title>{label_text}: {status_text}</title>"
        f'<clipPath id="r"><rect width="{total}" height="20" rx="3"/></clipPath>'
        f'<g clip-path="url(#r)">'
        f'<rect width="{label_width}" height="20" fill="#555"/>'
        f'<rect x="{label_width}" width="{status_width}" height="20" fill="{color}"/>'
        f"</g>"
        '<g fill="#fff" text-anchor="middle" '
        'font-family="Verdana,Geneva,DejaVu Sans,sans-serif" font-size="11">'
        f'<text x="{label_x}" y="15" fill="#010101" fill-opacity=".3">{label_text}</text>'
        f'<text x="{label_x}" y="14">{label_text}</text>'
        f'<text x="{status_x}" y="15" fill="#010101" fill-opacity=".3">{status_text}</text>'
        f'<text x="{status_x}" y="14">{status_text}</text>'
        "</g></svg>"
    )


def shield_color(status: str) -> str:
    return _SHIELD_COLOR[status]


def _text_width(value: str) -> int:
    return 7 * max(len(value), 1) + 12


def _xml(value: str) -> str:
    escaped: list[str] = []
    for char in value:
        code = ord(char)
        if code < 32 and char not in "\t\n\r":
            continue
        escaped.append(_XML.get(char, char))
    return "".join(escaped)
