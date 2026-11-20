"""Checkout, the customer portal, webhook entitlement, and confirmation.

Functions take a session, flush, and return. The route commits. Dodo is
called for checkout, plan change, the portal, and a subscription read.
A successful change-plan writes the workspace plan in this session. A new
checkout does not until Dodo reports the subscription active. A webhook
never deletes monitors, pings, or channels.
"""

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.billing.catalog import (
    PUBLIC_PLAN_CODES,
    Offer,
    billing_configured,
    calls_allowed,
    display_amounts,
    offers,
    paid_plan_code,
    plan_for_product,
    product_id_for,
)
from alertify.billing.client import DodoClient
from alertify.billing.errors import (
    BillingNotConfigured,
    BillingProviderError,
    NoBillingAccount,
    PlanAlreadyActive,
    SubscriptionNotFound,
)
from alertify.config import settings
from alertify.db.models.billing import BillingEvent, Subscription
from alertify.db.models.identity import Workspace
from alertify.db.models.monitoring import Monitor
from alertify.db.models.plan import Plan

_ACTIVATING = frozenset(
    {"subscription.active", "subscription.renewed", "subscription.plan_changed"}
)
_TERMINAL = frozenset(
    {
        "subscription.on_hold",
        "subscription.cancelled",
        "subscription.expired",
        "subscription.failed",
    }
)
_OPEN = frozenset({"active", "past_due"})
_TERMINAL_STATUS = frozenset({"on_hold", "cancelled", "expired", "failed"})


@dataclass(frozen=True)
class PlanSnapshot:
    code: str
    name: str
    max_monitors: int
    min_interval_seconds: int
    history_retention_days: int
    allowed_channels: list[str]


@dataclass(frozen=True)
class SubscriptionSnapshot:
    status: str | None
    interval: str | None
    cancel_at_period_end: bool
    current_period_ends_at: datetime | None


@dataclass(frozen=True)
class UsageSnapshot:
    monitors: int


@dataclass(frozen=True)
class PublicPlan:
    code: str
    name: str
    max_monitors: int
    min_interval_seconds: int
    history_retention_days: int
    allowed_channels: list[str]
    monthly_amount_cents: int
    yearly_amount_cents: int
    currency: str


@dataclass(frozen=True)
class BillingSnapshot:
    plan: PlanSnapshot
    usage: UsageSnapshot
    subscription: SubscriptionSnapshot | None
    offers: tuple[Offer, ...]
    billing_configured: bool


@dataclass(frozen=True)
class CheckoutResult:
    url: str | None


async def list_public_plans(session: AsyncSession) -> list[PublicPlan]:
    """Free, Pro, then MAX. The displayed name is the plan row, not the code."""
    rows = list(
        await session.scalars(select(Plan).where(Plan.code.in_(PUBLIC_PLAN_CODES)))
    )
    by_code = {row.code: row for row in rows}
    listed: list[PublicPlan] = []
    for code in PUBLIC_PLAN_CODES:
        row = by_code.get(code)
        if row is None:
            continue
        monthly, yearly, currency = display_amounts(row.code)
        listed.append(
            PublicPlan(
                code=row.code,
                name=row.name,
                max_monitors=row.max_monitors,
                min_interval_seconds=row.min_interval_seconds,
                history_retention_days=row.history_retention_days,
                allowed_channels=list(row.allowed_channels),
                monthly_amount_cents=monthly,
                yearly_amount_cents=yearly,
                currency=currency,
            )
        )
    return listed


async def billing_snapshot(session: AsyncSession, workspace_id: uuid.UUID) -> BillingSnapshot:
    """The plan, monitor usage, the subscription, and the four prices. No Dodo ids."""
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None:
        raise LookupError("Workspace is missing.")
    plan = await session.get(Plan, workspace.plan_id)
    if plan is None:
        raise LookupError("Plan is missing.")
    row = await _subscription(session, workspace_id)
    subscription = None
    if row is not None:
        subscription = SubscriptionSnapshot(
            status=row.status,
            interval=row.interval,
            cancel_at_period_end=row.cancel_at_period_end,
            current_period_ends_at=row.current_period_ends_at,
        )
    return BillingSnapshot(
        plan=PlanSnapshot(
            code=plan.code,
            name=plan.name,
            max_monitors=plan.max_monitors,
            min_interval_seconds=plan.min_interval_seconds,
            history_retention_days=plan.history_retention_days,
            allowed_channels=list(plan.allowed_channels),
        ),
        usage=UsageSnapshot(monitors=await _monitor_count(session, workspace_id)),
        subscription=subscription,
        offers=offers(),
        billing_configured=billing_configured(),
    )


async def start_checkout(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    email: str,
    name: str,
    plan: str,
    interval: str,
    client: DodoClient,
) -> CheckoutResult:
    """Open a checkout, or change the plan when one is already active."""
    if not calls_allowed():
        raise BillingNotConfigured
    product_id = product_id_for(plan, interval)
    if not product_id:
        raise BillingNotConfigured
    row = await _subscription(session, workspace_id)
    status = (row.status or "").lower() if row is not None else ""
    if row is not None and status in _OPEN:
        if (row.dodo_product_id or "").strip() == product_id:
            raise PlanAlreadyActive
        subscription_id = (row.dodo_subscription_id or "").strip()
        if not subscription_id:
            raise BillingProviderError
        await client.change_plan(
            subscription_id,
            {
                "product_id": product_id,
                "quantity": 1,
                "proration_billing_mode": "prorated_immediately_keep_cycle",
            },
        )
        await _apply_change(session, workspace_id, plan, product_id, interval)
        return CheckoutResult(url=None)
    url = await client.create_checkout(
        _checkout_body(workspace_id, email, name, plan, interval, product_id, row)
    )
    return CheckoutResult(url=url)


async def start_portal(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    client: DodoClient,
) -> str:
    """Return the Dodo portal link. A missing customer id is not created here."""
    if not calls_allowed():
        raise BillingNotConfigured
    row = await _subscription(session, workspace_id)
    customer_id = (row.dodo_customer_id or "").strip() if row is not None else ""
    if not customer_id:
        raise NoBillingAccount
    origin = settings.frontend_origin.rstrip("/")
    return await client.create_portal_session(customer_id, f"{origin}/settings/billing")


async def confirm_subscription(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    subscription_id: str,
    client: DodoClient,
) -> BillingSnapshot:
    """Apply an active Dodo subscription that belongs to this workspace.

    The subscription comes from Dodo. A status supplied by the browser is
    not an input. Status active uses the webhook apply path. Any other
    status leaves the plan where it is.
    """
    if not calls_allowed():
        raise BillingNotConfigured
    data = await client.retrieve_subscription(subscription_id)
    if _metadata_workspace(data) != workspace_id:
        raise SubscriptionNotFound
    if _status(data) == "active":
        workspace = await _locked_workspace(session, workspace_id)
        if workspace is None:
            raise LookupError("Workspace is missing.")
        await _apply(session, workspace, "subscription.active", data)
    return await billing_snapshot(session, workspace_id)


async def accept_webhook(
    session: AsyncSession,
    *,
    webhook_id: str,
    body: bytes,
) -> bool:
    """Store the webhook id, then apply it. False means the id was already stored.

    The id is inserted before the plan changes. A unique conflict applies
    nothing. An unknown workspace is stored and does not change a plan.
    """
    payload = _payload(body)
    event_type = _event_type(payload)
    data = _data(payload)
    if await _already_stored(session, webhook_id):
        return False
    event = BillingEvent(webhook_id=webhook_id, event_type=event_type, workspace_id=None)
    try:
        async with session.begin_nested():
            session.add(event)
            await session.flush()
    except IntegrityError as exc:
        if _is_duplicate_webhook(exc):
            session.expunge(event)
            return False
        raise

    claimed = _metadata_workspace(data)
    workspace = await _locked_workspace(session, claimed) if claimed is not None else None
    if claimed is not None and workspace is None:
        event.workspace_id = claimed
        await session.flush()
        return True
    if workspace is None:
        workspace = await _workspace_for_subscription(session, data)
    if workspace is None:
        await session.flush()
        return True

    event.workspace_id = workspace.id
    await _apply(session, workspace, event_type, data)
    await session.flush()
    return True


def _checkout_body(
    workspace_id: uuid.UUID,
    email: str,
    name: str,
    plan: str,
    interval: str,
    product_id: str,
    row: Subscription | None,
) -> dict[str, object]:
    # Docs: POST /checkouts. customer is NewCustomer or AttachExistingCustomer.
    origin = settings.frontend_origin.rstrip("/")
    customer: dict[str, str]
    customer_id = (row.dodo_customer_id or "").strip() if row is not None else ""
    if customer_id:
        customer = {"customer_id": customer_id}
    else:
        customer = {"email": email, "name": name}
    return {
        "product_cart": [{"product_id": product_id, "quantity": 1}],
        "return_url": f"{origin}/pricing?checkout=success",
        "metadata": {
            "workspace_id": str(workspace_id),
            "plan_code": plan,
            "interval": interval,
        },
        "customer": customer,
    }


async def _apply(
    session: AsyncSession,
    workspace: Workspace,
    event_type: str,
    data: dict[str, object],
) -> None:
    status = _status(data)
    cancel = _cancel_flag(data)
    code, interval = _paid_plan(data)
    keep_paid = cancel is True and status == "active"
    fields = _subscription_fields(data, interval)

    if event_type in _ACTIVATING:
        if code is not None:
            await _assign_plan(session, workspace, code)
        fields["status"] = status or "active"
        if cancel is not None:
            fields["cancel_at_period_end"] = cancel
        await _upsert_subscription(session, workspace.id, fields)
        return

    if event_type == "subscription.past_due":
        fields["status"] = "past_due"
        if cancel is not None:
            fields["cancel_at_period_end"] = cancel
        await _upsert_subscription(session, workspace.id, fields)
        return

    if event_type in _TERMINAL:
        if keep_paid:
            fields["status"] = "active"
            fields["cancel_at_period_end"] = True
            await _upsert_subscription(session, workspace.id, fields)
            return
        await _assign_plan(session, workspace, "free")
        fields["status"] = status if status in _TERMINAL_STATUS else event_type.split(".", 1)[1]
        if cancel is not None:
            fields["cancel_at_period_end"] = cancel
        await _upsert_subscription(session, workspace.id, fields)
        return

    if keep_paid:
        fields["status"] = "active"
        fields["cancel_at_period_end"] = True
        await _upsert_subscription(session, workspace.id, fields)


async def _apply_change(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    plan: str,
    product_id: str,
    interval: str,
) -> None:
    """Write the target plan after Dodo has accepted the change.

    The product id and interval move with the plan. A caller that never
    reaches this function, including a failed Dodo call and a new checkout,
    leaves plan_id where it was.
    """
    workspace = await _locked_workspace(session, workspace_id)
    if workspace is None:
        raise LookupError("Workspace is missing.")
    current = await session.scalar(
        select(Subscription)
        .where(Subscription.workspace_id == workspace_id)
        .with_for_update()
    )
    if current is None:
        raise LookupError("Subscription is missing.")
    await _assign_plan(session, workspace, plan)
    current.dodo_product_id = product_id
    current.interval = interval
    await session.flush()


async def _monitor_count(session: AsyncSession, workspace_id: uuid.UUID) -> int:
    count = await session.scalar(
        select(func.count(Monitor.id)).where(Monitor.workspace_id == workspace_id)
    )
    return int(count or 0)


async def _assign_plan(session: AsyncSession, workspace: Workspace, code: str) -> None:
    plan_id = await session.scalar(select(Plan.id).where(Plan.code == code))
    if plan_id is not None:
        workspace.plan_id = plan_id


def _subscription_fields(data: dict[str, object], interval: str | None) -> dict[str, object]:
    fields: dict[str, object] = {}
    product_id = _text(data.get("product_id"))
    if product_id is not None:
        fields["dodo_product_id"] = product_id
    subscription_id = _text(data.get("subscription_id"))
    if subscription_id is not None:
        fields["dodo_subscription_id"] = subscription_id
    customer_id = _customer_id(data)
    if customer_id is not None:
        fields["dodo_customer_id"] = customer_id
    if interval is not None:
        fields["interval"] = interval
    if "next_billing_date" in data:
        parsed = _timestamp(data.get("next_billing_date"))
        if parsed is not None or data.get("next_billing_date") is None:
            fields["current_period_ends_at"] = parsed
    return fields


async def _upsert_subscription(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    fields: dict[str, object],
) -> None:
    row = await session.scalar(
        select(Subscription)
        .where(Subscription.workspace_id == workspace_id)
        .with_for_update()
    )
    if row is None:
        row = Subscription(
            workspace_id=workspace_id,
            cancel_at_period_end=bool(fields.get("cancel_at_period_end", False)),
        )
        _assign(row, fields)
        session.add(row)
        try:
            async with session.begin_nested():
                await session.flush()
        except IntegrityError:
            existing = await session.scalar(
                select(Subscription)
                .where(Subscription.workspace_id == workspace_id)
                .with_for_update()
            )
            if existing is None:
                raise
            _assign(existing, fields)
            await session.flush()
        return
    _assign(row, fields)
    await session.flush()


def _assign(row: Subscription, fields: dict[str, object]) -> None:
    for name, value in fields.items():
        setattr(row, name, value)


async def _subscription(session: AsyncSession, workspace_id: uuid.UUID) -> Subscription | None:
    return await session.scalar(
        select(Subscription).where(Subscription.workspace_id == workspace_id)
    )


async def _already_stored(session: AsyncSession, webhook_id: str) -> bool:
    found = await session.scalar(
        select(BillingEvent.id).where(BillingEvent.webhook_id == webhook_id)
    )
    return found is not None


async def _locked_workspace(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> Workspace | None:
    return await session.scalar(
        select(Workspace).where(Workspace.id == workspace_id).with_for_update()
    )


async def _workspace_for_subscription(
    session: AsyncSession,
    data: dict[str, object],
) -> Workspace | None:
    subscription_id = _text(data.get("subscription_id"))
    if subscription_id is None:
        return None
    row = await session.scalar(
        select(Subscription).where(Subscription.dodo_subscription_id == subscription_id)
    )
    if row is None:
        return None
    return await _locked_workspace(session, row.workspace_id)


def _paid_plan(data: dict[str, object]) -> tuple[str | None, str | None]:
    product_id = _text(data.get("product_id"))
    if product_id is not None:
        mapped = plan_for_product(product_id)
        if mapped is not None:
            return mapped
    metadata = _metadata(data)
    code = paid_plan_code(metadata.get("plan_code"))
    interval = _interval(metadata.get("interval")) or _interval(data.get("payment_frequency_interval"))
    if code is not None:
        return code, interval
    return None, interval


def _metadata_workspace(data: dict[str, object]) -> uuid.UUID | None:
    return _uuid(_metadata(data).get("workspace_id"))


def _metadata(data: dict[str, object]) -> dict[str, object]:
    metadata = data.get("metadata")
    if isinstance(metadata, dict):
        return metadata
    return {}


def _customer_id(data: dict[str, object]) -> str | None:
    customer = data.get("customer")
    if isinstance(customer, dict):
        found = _text(customer.get("customer_id"))
        if found is not None:
            return found
    return _text(data.get("customer_id"))


def _status(data: dict[str, object]) -> str | None:
    value = _text(data.get("status"))
    if value is None:
        return None
    return value.lower()


def _cancel_flag(data: dict[str, object]) -> bool | None:
    if "cancel_at_next_billing_date" not in data:
        return None
    value = data.get("cancel_at_next_billing_date")
    if isinstance(value, bool):
        return value
    return None


def _interval(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if cleaned == "month":
        return "month"
    if cleaned == "year":
        return "year"
    return None


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text_value = value.strip()
    if text_value.endswith("Z"):
        text_value = text_value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text_value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _uuid(value: object) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return uuid.UUID(value.strip())
    except ValueError:
        return None


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned


def _payload(body: bytes) -> dict[str, object] | None:
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, dict):
        return parsed
    return None


def _event_type(payload: dict[str, object] | None) -> str:
    if payload is None:
        return "unknown"
    for key in ("type", "event_type"):
        value = _text(payload.get(key))
        if value is not None:
            return value
    return "unknown"


def _data(payload: dict[str, object] | None) -> dict[str, object]:
    if payload is None:
        return {}
    data = payload.get("data")
    if isinstance(data, dict):
        return data
    if "subscription_id" in payload or "metadata" in payload:
        return payload
    return {}


def _is_duplicate_webhook(exc: IntegrityError) -> bool:
    name = _constraint_name(exc) or ""
    if "webhook_id" in name:
        return True
    text_value = str(exc.orig) if exc.orig is not None else str(exc)
    return "webhook_id" in text_value


def _constraint_name(exc: IntegrityError) -> str | None:
    orig = getattr(exc, "orig", None)
    seen: set[int] = set()
    while orig is not None and id(orig) not in seen:
        seen.add(id(orig))
        name = getattr(orig, "constraint_name", None)
        if name:
            return str(name)
        orig = getattr(orig, "orig", None) or getattr(orig, "__cause__", None)
    return None
