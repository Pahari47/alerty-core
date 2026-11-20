"""HTTP bodies for /v1/billing and /v1/plans. Responses do not include Dodo ids."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

PlanCode = Literal["pro", "agency"]
Interval = Literal["month", "year"]


class CheckoutRequest(BaseModel):
    plan: PlanCode
    interval: Interval


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subscription_id: str

    @field_validator("subscription_id", mode="before")
    @classmethod
    def subscription_id_not_blank(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Subscription id must not be blank")
        return cleaned


class PlanResponse(BaseModel):
    code: str
    name: str
    max_monitors: int
    min_interval_seconds: int
    history_retention_days: int
    allowed_channels: list[str]


class PublicPlanResponse(BaseModel):
    code: str
    name: str
    max_monitors: int
    min_interval_seconds: int
    history_retention_days: int
    allowed_channels: list[str]
    monthly_amount_cents: int
    yearly_amount_cents: int
    currency: str


class PlansResponse(BaseModel):
    plans: list[PublicPlanResponse]


class UsageResponse(BaseModel):
    monitors: int


class SubscriptionResponse(BaseModel):
    status: str | None
    interval: str | None
    cancel_at_period_end: bool
    current_period_ends_at: datetime | None


class OfferResponse(BaseModel):
    plan: str
    interval: str
    amount_cents: int
    currency: str
    configured: bool


class BillingResponse(BaseModel):
    plan: PlanResponse
    usage: UsageResponse
    subscription: SubscriptionResponse | None
    offers: list[OfferResponse]
    billing_configured: bool


class CheckoutResponse(BaseModel):
    url: str | None


class PortalResponse(BaseModel):
    url: str
