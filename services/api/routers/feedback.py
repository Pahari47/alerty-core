"""Thin feedback route. Rules live in alertify.feedback."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import AuthContext
from alertify.feedback import InvalidFeedback, create_feedback
from services.api.deps import get_session
from services.api.feedback_schemas import FeedbackRequest, FeedbackResponse
from services.api.limits import limit_feedback

router = APIRouter(prefix="/v1/feedback", tags=["feedback"])


@router.post("", status_code=201, response_model=FeedbackResponse)
async def create_feedback_route(
    body: FeedbackRequest,
    context: AuthContext = Depends(limit_feedback),
    session: AsyncSession = Depends(get_session),
) -> FeedbackResponse:
    try:
        row = await create_feedback(
            session,
            context.workspace.id,
            context.user.id,
            body.message,
        )
    except InvalidFeedback as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await session.commit()
    return FeedbackResponse(id=row.id, created_at=row.created_at)
