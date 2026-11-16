"""Turn capped ping bytes into the text stored on the row."""


def decode_body(data: bytes) -> str | None:
    """Decode UTF-8 and drop invalid bytes, including a character split by the cap.

    NUL bytes are removed because Postgres text cannot store them. An empty
    result is ``None`` so the column stores null. The caller keeps only the
    capped prefix; this function does not read past ``data``.
    """
    if not data:
        return None
    text = data.decode("utf-8", errors="ignore").replace("\x00", "")
    if text == "":
        return None
    return text
