"""HTTP bodies for POST /v1/feedback. The message is not returned."""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field, field_validator


class FeedbackRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)

    @field_validator("message", mode="before")
    @classmethod
    def strip_message(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("Message must be a string")
        return value.strip()


class FeedbackResponse(BaseModel):
    id: uuid.UUID
    created_at: datetime
