"""Thin billing routes. Rules live in alertify.billing."""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.service import AuthContext
from alertify.billing import (
    BillingNotConfigured,
    BillingProviderError,
    BillingSnapshot,
    DodoClient,
    NoBillingAccount,
    PlanAlreadyActive,
    SubscriptionNotFound,
    accept_webhook,
    billing_snapshot,
    confirm_subscription,
    list_public_plans,
    start_checkout,
    start_portal,
    verify_webhook,
)
from alertify.config import settings
from alertify.db.models.enums import MemberRole
from services.api.billing_schemas import (
    BillingResponse,
    CheckoutRequest,
    CheckoutResponse,
    ConfirmRequest,
    OfferResponse,
    PlanResponse,
    PlansResponse,
    PortalResponse,
    PublicPlanResponse,
    SubscriptionResponse,
    UsageResponse,
)
from services.api.deps import get_dodo_client, get_session
from services.api.limits import (
    limit_billing,
    limit_billing_read,
    limit_billing_webhook,
    limit_plans,
)

router = APIRouter(prefix="/v1/billing", tags=["billing"])
plans_router = APIRouter(prefix="/v1", tags=["plans"])

_OWNER_DETAIL = "Only an owner can change billing."
_SIGNATURE_DETAIL = "Invalid webhook signature."
_DOMAIN_ERRORS = (BillingNotConfigured, PlanAlreadyActive, NoBillingAccount)


@plans_router.get("/plans", response_model=PlansResponse)
async def get_plans(
    _: None = Depends(limit_plans),
    session: AsyncSession = Depends(get_session),
) -> PlansResponse:
    """No session and no API key. A bearer token is ignored, so last_used_at stays unset."""
    rows = await list_public_plans(session)
    return PlansResponse(
        plans=[
            PublicPlanResponse(
                code=row.code,
                name=row.name,
                max_monitors=row.max_monitors,
                min_interval_seconds=row.min_interval_seconds,
                history_retention_days=row.history_retention_days,
                allowed_channels=row.allowed_channels,
                monthly_amount_cents=row.monthly_amount_cents,
                yearly_amount_cents=row.yearly_amount_cents,
                currency=row.currency,
            )
            for row in rows
        ]
    )


@router.get("", response_model=BillingResponse)
async def get_billing(
    context: AuthContext = Depends(limit_billing_read),
    session: AsyncSession = Depends(get_session),
) -> BillingResponse:
    snapshot = await billing_snapshot(session, context.workspace.id)
    return _billing_response(snapshot)


@router.post("/checkout", response_model=CheckoutResponse)
async def checkout(
    body: CheckoutRequest,
    context: AuthContext = Depends(limit_billing),
    session: AsyncSession = Depends(get_session),
    client: DodoClient = Depends(get_dodo_client),
) -> CheckoutResponse:
    _require_owner(context)
    try:
        result = await start_checkout(
            session,
            workspace_id=context.workspace.id,
            email=context.user.email,
            name=context.user.name,
            plan=body.plan,
            interval=body.interval,
            client=client,
        )
    except _DOMAIN_ERRORS as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BillingProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    await session.commit()
    return CheckoutResponse(url=result.url)


@router.post("/confirm", response_model=BillingResponse)
async def confirm(
    body: ConfirmRequest,
    context: AuthContext = Depends(limit_billing),
    session: AsyncSession = Depends(get_session),
    client: DodoClient = Depends(get_dodo_client),
) -> BillingResponse:
    _require_owner(context)
    try:
        snapshot = await confirm_subscription(
            session,
            workspace_id=context.workspace.id,
            subscription_id=body.subscription_id,
            client=client,
        )
    except SubscriptionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except _DOMAIN_ERRORS as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BillingProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    await session.commit()
    return _billing_response(snapshot)


@router.post("/portal", response_model=PortalResponse)
async def portal(
    context: AuthContext = Depends(limit_billing),
    session: AsyncSession = Depends(get_session),
    client: DodoClient = Depends(get_dodo_client),
) -> PortalResponse:
    _require_owner(context)
    try:
        url = await start_portal(session, context.workspace.id, client)
    except _DOMAIN_ERRORS as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BillingProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    await session.commit()
    return PortalResponse(url=url)


@router.post("/webhook", dependencies=[Depends(limit_billing_webhook)])
async def webhook(
    request: Request,
    session: AsyncSession = Depends(get_session),
    webhook_id: str | None = Header(default=None, alias="webhook-id"),
    webhook_timestamp: str | None = Header(default=None, alias="webhook-timestamp"),
    webhook_signature: str | None = Header(default=None, alias="webhook-signature"),
) -> dict[str, bool]:
    """No session and no API key. A bad signature is 401 and stores nothing."""
    body = await request.body()
    if not verify_webhook(
        secret=settings.dodo_payments_webhook_key,
        webhook_id=webhook_id,
        webhook_timestamp=webhook_timestamp,
        body=body,
        signature_header=webhook_signature,
        now=datetime.now(timezone.utc),
    ):
        raise HTTPException(status_code=401, detail=_SIGNATURE_DETAIL)
    await accept_webhook(session, webhook_id=webhook_id or "", body=body)
    await session.commit()
    return {"received": True}


def _require_owner(context: AuthContext) -> None:
    if context.role != MemberRole.OWNER.value:
        raise HTTPException(status_code=403, detail=_OWNER_DETAIL)


def _billing_response(snapshot: BillingSnapshot) -> BillingResponse:
    subscription = None
    if snapshot.subscription is not None:
        subscription = SubscriptionResponse(
            status=snapshot.subscription.status,
            interval=snapshot.subscription.interval,
            cancel_at_period_end=snapshot.subscription.cancel_at_period_end,
            current_period_ends_at=snapshot.subscription.current_period_ends_at,
        )
    return BillingResponse(
        plan=PlanResponse(
            code=snapshot.plan.code,
            name=snapshot.plan.name,
            max_monitors=snapshot.plan.max_monitors,
            min_interval_seconds=snapshot.plan.min_interval_seconds,
            history_retention_days=snapshot.plan.history_retention_days,
            allowed_channels=snapshot.plan.allowed_channels,
        ),
        usage=UsageResponse(monitors=snapshot.usage.monitors),
        subscription=subscription,
        offers=[
            OfferResponse(
                plan=offer.plan,
                interval=offer.interval,
                amount_cents=offer.amount_cents,
                currency=offer.currency,
                configured=offer.configured,
            )
            for offer in snapshot.offers
        ],
        billing_configured=snapshot.billing_configured,
    )
