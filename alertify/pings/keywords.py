"""Classify a POST of the success URL when keyword filtering is on.

Keywords in one list are separated by commas. Each piece is trimmed, and an
empty piece is skipped. A keyword matches when it is a case-sensitive
substring of the stored body. The first list that matches wins: failure,
then success, then start. No match follows ``keyword_no_match``.
"""

from alertify.db.models.enums import KeywordNoMatch, PingKind


def classify_filtered_success(
    *,
    failure_keywords: str,
    success_keywords: str,
    start_keywords: str,
    keyword_no_match: str,
    stored_body: str | None,
) -> PingKind:
    """Return the ping kind for one filtered POST of the success URL.

    ``stored_body`` is the body that will be saved, or None when that body is
    empty. No match with ``ignore`` is an ignored ping. Any other no-match
    value is a fail.
    """
    body = stored_body or ""
    if _list_matches(failure_keywords, body):
        return PingKind.FAIL
    if _list_matches(success_keywords, body):
        return PingKind.SUCCESS
    if _list_matches(start_keywords, body):
        return PingKind.START
    if keyword_no_match == KeywordNoMatch.IGNORE.value:
        return PingKind.IGNORED
    return PingKind.FAIL


def _list_matches(raw: str, body: str) -> bool:
    """True when any trimmed comma-separated piece is a substring of ``body``."""
    for piece in raw.split(","):
        keyword = piece.strip()
        if keyword and keyword in body:
            return True
    return False
