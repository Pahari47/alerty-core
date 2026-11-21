"""Public badge. No session and no API key. The handler does not log the token."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.badges import BadgeNotFound, resolve_badge
from services.api.badge_drawing import render_badge_svg, shield_color
from services.api.deps import get_session
from services.api.limits import limit_badge

router = APIRouter(tags=["badges"])

_FORMATS = frozenset({"svg", "json", "shields"})
_BAD_FORMAT = "Format must be svg, json, or shields."
_CACHE = {"Cache-Control": "no-cache"}


@router.get("/badge/{token}")
async def get_badge(
    token: str,
    _: None = Depends(limit_badge),
    badge_format: Annotated[str | None, Query(alias="format")] = None,
    session: AsyncSession = Depends(get_session),
) -> Response:
    chosen = "svg" if badge_format is None else badge_format
    if chosen not in _FORMATS:
        raise HTTPException(status_code=400, detail=_BAD_FORMAT)
    try:
        result = await resolve_badge(session, token)
    except BadgeNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if chosen == "json":
        return JSONResponse(
            content={"label": result.label, "status": result.status},
            headers=_CACHE,
        )
    if chosen == "shields":
        return JSONResponse(
            content={
                "schemaVersion": 1,
                "label": result.label,
                "message": result.status,
                "color": shield_color(result.status),
            },
            headers=_CACHE,
        )
    return Response(
        content=render_badge_svg(result.label, result.status),
        media_type="image/svg+xml",
        headers=_CACHE,
    )
