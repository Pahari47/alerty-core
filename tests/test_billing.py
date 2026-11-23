"""Dodo test-mode billing. HTTP to Dodo is mocked. Nothing here dials out."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text

from alertify.billing.client import HttpxDodoClient
from alertify.billing.errors import BillingNotConfigured, BillingProviderError, SubscriptionNotFound
from alertify.billing.signatures import verify_webhook
from alertify.config import Settings, settings
from alertify.db.models.billing import BillingEvent, Subscription
from alertify.db.models.enums import ChannelType, MemberRole
from alertify.db.models.identity import ApiKey, Workspace, WorkspaceMember
from alertify.db.models.monitoring import Monitor
from alertify.db.models.plan import Plan
from alertify.db.session import engine, session_factory
from services.api.deps import get_dodo_client
from services.api.main import app
from tests.conftest import _open_client, _run_alembic, confirm_signup

UTC = timezone.utc
_PASSWORD = "correct-horse"
_API_KEY = "dodo_test_not_a_real_key"
_WEBHOOK_SECRET = "whsec_" + base64.b64encode(b"test-webhook-key").decode("ascii")
_RAW_SECRET = "plain-webhook-secret"
_CHECKOUT_URL = "https://test.dodopayments.com/checkout/session_test"
_PORTAL_URL = "https://test.dodopayments.com/customers/portal_test"
_FREE = ["email", "slack", "telegram", "webhook", "discord", "ntfy"]
_PAID = [*_FREE, "pagerduty", "msteams", "apprise"]
_FIELDS = (
    "dodo_payments_api_key",
    "dodo_payments_webhook_key",
    "dodo_payments_base_url",
    "dodo_product_pro_monthly",
    "dodo_product_pro_yearly",
    "dodo_product_max_monthly",
    "dodo_product_max_yearly",
)
_NOT_CONFIGURED = {"detail": "Billing is not configured."}
_ALREADY_ACTIVE = {"detail": "This plan is already active."}
_NO_ACCOUNT = {"detail": "No billing account yet."}
_SUBSCRIPTION_MISSING = {"detail": "Subscription not found."}
_PROVIDER_FAILED = {"detail": "Billing provider request failed."}
_SCHEDULE = {"type": "interval", "every": 5, "unit": "minutes"}


class FakeDodo:
    """Records Dodo calls. It never opens a socket."""

    def __init__(self, *, fail_change: bool = False) -> None:
        self.fail_change = fail_change
        self.checkouts: list[dict[str, object]] = []
        self.changes: list[dict[str, object]] = []
        self.portals: list[dict[str, str]] = []
        self.retrieved: list[str] = []
        self.subscription: dict[str, object] | None = None
        self.retrieve_error: Exception | None = None

    async def create_checkout(self, body: Mapping[str, object]) -> str:
        self.checkouts.append(dict(body))
        return _CHECKOUT_URL

    async def change_plan(self, subscription_id: str, body: Mapping[str, object]) -> None:
        if self.fail_change:
            raise BillingProviderError
        self.changes.append({"subscription_id": subscription_id, **dict(body)})

    async def create_portal_session(self, customer_id: str, return_url: str) -> str:
        self.portals.append({"customer_id": customer_id, "return_url": return_url})
        return _PORTAL_URL

    async def retrieve_subscription(self, subscription_id: str) -> dict[str, object]:
        self.retrieved.append(subscription_id)
        if self.retrieve_error is not None:
            raise self.retrieve_error
        if self.subscription is None:
            raise SubscriptionNotFound
        return dict(self.subscription)


def _install(fake: FakeDodo) -> None:
    app.dependency_overrides[get_dodo_client] = lambda: fake


@contextmanager
def _configured(**overrides: str) -> Iterator[None]:
    saved = {name: getattr(settings, name) for name in _FIELDS}
    settings.dodo_payments_api_key = _API_KEY
    settings.dodo_payments_webhook_key = _WEBHOOK_SECRET
    settings.dodo_payments_base_url = "https://test.dodopayments.com"
    settings.dodo_product_pro_monthly = "pdt_pro_month"
    settings.dodo_product_pro_yearly = "pdt_pro_year"
    settings.dodo_product_max_monthly = "pdt_max_month"
    settings.dodo_product_max_yearly = "pdt_max_year"
    for name, value in overrides.items():
        setattr(settings, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(settings, name, value)


def test_max_env_names_fill_the_product_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DODO_PRODUCT_MAX_MONTHLY", "pdt_max_month")
    monkeypatch.setenv("DODO_PRODUCT_MAX_YEARLY", "pdt_max_year")
    fresh = Settings(_env_file=None)
    assert fresh.dodo_product_max_monthly == "pdt_max_month"
    assert fresh.dodo_product_max_yearly == "pdt_max_year"


def _sign(body: bytes, *, webhook_id: str, timestamp: str, secret: str = _WEBHOOK_SECRET) -> str:
    if secret.startswith("whsec_"):
        key = base64.b64decode(secret[len("whsec_") :], validate=True)
    else:
        key = secret.encode()
    message = f"{webhook_id}.{timestamp}.".encode() + body
    digest = hmac.new(key, message, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode("ascii")


def _payload(
    event_type: str,
    workspace_id: uuid.UUID | None,
    *,
    product_id: str = "pdt_pro_month",
    status: str = "active",
    subscription_id: str = "sub_123",
    customer_id: str = "cus_123",
    cancel: bool | None = False,
    plan_code: str | None = "pro",
    interval: str = "month",
    next_billing_date: str | None = "2026-12-21T00:00:00Z",
) -> dict[str, object]:
    metadata: dict[str, str] = {}
    if workspace_id is not None:
        metadata["workspace_id"] = str(workspace_id)
    if plan_code is not None:
        metadata["plan_code"] = plan_code
    if interval:
        metadata["interval"] = interval
    data: dict[str, object] = {
        "subscription_id": subscription_id,
        "product_id": product_id,
        "status": status,
        "customer": {"customer_id": customer_id, "email": "ada@example.com", "name": "Ada"},
        "metadata": metadata,
        "payment_frequency_interval": "Month" if interval == "month" else "Year",
    }
    if cancel is not None:
        data["cancel_at_next_billing_date"] = cancel
    if next_billing_date is not None:
        data["next_billing_date"] = next_billing_date
    return {"type": event_type, "data": data}


def _dodo_subscription(
    workspace_id: uuid.UUID | None,
    **kwargs: object,
) -> dict[str, object]:
    data = _payload("subscription.active", workspace_id, **kwargs)["data"]
    assert isinstance(data, dict)
    return data


async def _signup(client: AsyncClient, email: str = "ada@example.com") -> uuid.UUID:
    response = await client.post(
        "/v1/auth/signup",
        json={"name": "Ada", "email": email, "password": _PASSWORD},
    )
    assert response.status_code == 201
    confirmed = await confirm_signup(client, email)
    workspace = confirmed["workspace"]
    assert isinstance(workspace, dict)
    return uuid.UUID(str(workspace["id"]))


async def _post_webhook(
    client: AsyncClient,
    payload: dict[str, object],
    webhook_id: str,
    *,
    signature: str | None = None,
    timestamp: str | None = None,
    secret: str = _WEBHOOK_SECRET,
) -> httpx.Response:
    body = json.dumps(payload).encode()
    stamp = timestamp if timestamp is not None else str(int(time.time()))
    signed = signature if signature is not None else _sign(
        body, webhook_id=webhook_id, timestamp=stamp, secret=secret
    )
    return await client.post(
        "/v1/billing/webhook",
        content=body,
        headers={
            "webhook-id": webhook_id,
            "webhook-timestamp": stamp,
            "webhook-signature": signed,
            "content-type": "application/json",
        },
    )


async def _plan_code(workspace_id: uuid.UUID) -> str:
    async with session_factory() as session:
        workspace = await session.get(Workspace, workspace_id)
        assert workspace is not None
        plan = await session.get(Plan, workspace.plan_id)
        assert plan is not None
        return plan.code


async def _monitor_count() -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(Monitor)) or 0)


async def test_seeded_plans() -> None:
    async with session_factory() as session:
        plans = list(await session.scalars(select(Plan).order_by(Plan.code)))
    by_code = {plan.code: plan for plan in plans}
    assert set(by_code) == {"agency", "free", "pro"}
    free = by_code["free"]
    pro = by_code["pro"]
    agency = by_code["agency"]
    assert free.is_default is True
    assert pro.is_default is False
    assert agency.is_default is False
    assert free.max_monitors == 20
    assert pro.max_monitors == 100
    assert agency.max_monitors == 500
    assert free.min_interval_seconds == pro.min_interval_seconds == agency.min_interval_seconds == 60
    assert free.history_retention_days == 14
    assert pro.history_retention_days == 90
    assert agency.history_retention_days == 365
    assert list(free.allowed_channels) == _FREE
    assert list(pro.allowed_channels) == _PAID
    assert list(agency.allowed_channels) == _PAID
    assert free.name == "Free"
    assert pro.name == "Pro"
    assert agency.name == "MAX"
    assert agency.code == "agency"
    assert {item.value for item in ChannelType} >= {"pagerduty", "msteams", "apprise"}


async def test_public_plans_include_max_and_the_six_amounts(client: AsyncClient) -> None:
    logged_out = await client.get("/v1/plans")
    assert logged_out.status_code == 200
    plans = logged_out.json()["plans"]
    assert [item["code"] for item in plans] == ["free", "pro", "agency"]
    assert set(plans[0]) == {
        "code",
        "name",
        "max_monitors",
        "min_interval_seconds",
        "history_retention_days",
        "allowed_channels",
        "monthly_amount_cents",
        "yearly_amount_cents",
        "currency",
    }
    by_code = {item["code"]: item for item in plans}
    assert by_code["free"]["name"] == "Free"
    assert by_code["pro"]["name"] == "Pro"
    assert by_code["agency"]["name"] == "MAX"
    assert by_code["agency"]["code"] == "agency"
    assert [
        (item["monthly_amount_cents"], item["yearly_amount_cents"], item["currency"])
        for item in plans
    ] == [
        (0, 0, "USD"),
        (1600, 16000, "USD"),
        (3900, 39000, "USD"),
    ]
    assert by_code["free"]["max_monitors"] == 20
    assert by_code["pro"]["max_monitors"] == 100
    assert by_code["agency"]["max_monitors"] == 500
    assert by_code["agency"]["min_interval_seconds"] == 60
    assert by_code["agency"]["history_retention_days"] == 365
    assert by_code["agency"]["allowed_channels"] == _PAID

    await _signup(client)
    created = await client.post("/v1/api-keys", json={"name": "CI"})
    assert created.status_code == 201
    raw = created.json()["key"]
    async with _open_client() as bearer:
        authed = await bearer.get("/v1/plans", headers={"Authorization": f"Bearer {raw}"})
    assert authed.status_code == 200
    assert authed.json()["plans"][2]["name"] == "MAX"
    async with session_factory() as session:
        key = await session.scalar(select(ApiKey))
        assert key is not None
        assert key.last_used_at is None


async def test_billing_usage_counts_monitors_in_the_workspace(client: AsyncClient) -> None:
    await _signup(client)
    empty = await client.get("/v1/billing")
    assert empty.status_code == 200
    assert empty.json()["usage"] == {"monitors": 0}
    created = await client.post(
        "/v1/monitors",
        json={"name": "Nightly backup", "grace_period_seconds": 300, "schedule": _SCHEDULE},
    )
    assert created.status_code == 201
    counted = await client.get("/v1/billing")
    assert counted.json()["usage"] == {"monitors": 1}
    async with _open_client() as other:
        await _signup(other, email="grace@example.com")
        theirs = await other.get("/v1/billing")
    assert theirs.status_code == 200
    assert theirs.json()["usage"] == {"monitors": 0}
    assert (await client.get("/v1/billing")).json()["usage"] == {"monitors": 1}


async def test_get_billing_hides_dodo_ids_and_reports_configuration(client: AsyncClient) -> None:
    await _signup(client)
    plain = await client.get("/v1/billing")
    assert plain.status_code == 200
    body = plain.json()
    assert set(body) == {"plan", "usage", "subscription", "offers", "billing_configured"}
    assert body["usage"] == {"monitors": 0}
    assert body["billing_configured"] is False
    assert body["subscription"] is None
    assert body["plan"]["code"] == "free"
    assert body["plan"]["name"] == "Free"
    assert body["plan"]["history_retention_days"] == 14
    assert body["plan"]["allowed_channels"] == _FREE
    assert [(item["plan"], item["interval"], item["amount_cents"], item["currency"]) for item in body["offers"]] == [
        ("pro", "month", 1600, "USD"),
        ("pro", "year", 16000, "USD"),
        ("agency", "month", 3900, "USD"),
        ("agency", "year", 39000, "USD"),
    ]
    assert [item["configured"] for item in body["offers"]] == [False, False, False, False]

    with _configured(dodo_product_pro_yearly="", dodo_product_max_monthly="", dodo_product_max_yearly=""):
        partial = await client.get("/v1/billing")
    assert partial.status_code == 200
    partial_body = partial.json()
    assert partial_body["billing_configured"] is False
    assert [item["configured"] for item in partial_body["offers"]] == [True, False, False, False]
    assert "pdt_pro_month" not in partial.text
    assert _API_KEY not in partial.text


async def test_checkout_is_400_when_unconfigured(client: AsyncClient) -> None:
    await _signup(client)
    fake = FakeDodo()
    _install(fake)
    rejected = await client.post(
        "/v1/billing/checkout",
        json={"plan": "pro", "interval": "month"},
    )
    assert rejected.status_code == 400
    assert rejected.json() == _NOT_CONFIGURED
    assert fake.checkouts == []

    with _configured(dodo_product_pro_yearly=""):
        still = await client.post(
            "/v1/billing/checkout",
            json={"plan": "pro", "interval": "month"},
        )
    assert still.status_code == 400
    assert still.json() == _NOT_CONFIGURED
    assert fake.checkouts == []


async def test_checkout_rejects_a_free_plan(client: AsyncClient) -> None:
    await _signup(client)
    rejected = await client.post(
        "/v1/billing/checkout",
        json={"plan": "free", "interval": "month"},
    )
    assert rejected.status_code == 422


async def test_owner_checkout_returns_the_mocked_url(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    fake = FakeDodo()
    _install(fake)
    with _configured():
        created = await client.post(
            "/v1/billing/checkout",
            json={"plan": "pro", "interval": "month"},
        )
    assert created.status_code == 200
    assert created.json() == {"url": _CHECKOUT_URL}
    assert fake.checkouts == [
        {
            "product_cart": [{"product_id": "pdt_pro_month", "quantity": 1}],
            "return_url": "http://localhost:3000/pricing?checkout=success",
            "metadata": {
                "workspace_id": str(workspace_id),
                "plan_code": "pro",
                "interval": "month",
            },
            "customer": {"email": "ada@example.com", "name": "Ada"},
        }
    ]
    assert _API_KEY not in created.text
    assert await _plan_code(workspace_id) == "free"
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Subscription)) == 0


async def test_member_checkout_is_403(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    async with session_factory() as session:
        membership = await session.scalar(
            select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id)
        )
        assert membership is not None
        membership.role = MemberRole.MEMBER.value
        await session.commit()
    fake = FakeDodo()
    _install(fake)
    with _configured():
        denied = await client.post(
            "/v1/billing/checkout",
            json={"plan": "agency", "interval": "year"},
        )
        listed = await client.get("/v1/billing")
    assert denied.status_code == 403
    assert denied.json() == {"detail": "Only an owner can change billing."}
    assert fake.checkouts == []
    assert listed.status_code == 200
    assert listed.json()["plan"]["code"] == "free"


async def test_bearer_key_get_billing_is_403_and_changes_nothing(client: AsyncClient) -> None:
    await _signup(client)
    created = await client.post("/v1/api-keys", json={"name": "CI"})
    assert created.status_code == 201
    raw = created.json()["key"]
    denied = await client.get("/v1/billing", headers={"Authorization": f"Bearer {raw}"})
    assert denied.status_code == 403
    assert denied.json() == {"detail": "Billing requires a signed-in session."}
    async with session_factory() as session:
        key = await session.scalar(select(ApiKey))
        assert key is not None
        assert key.last_used_at is None
        assert key.revoked_at is None
    allowed = await client.get("/v1/billing")
    assert allowed.status_code == 200
    used = await client.get("/v1/workspace", headers={"Authorization": f"Bearer {raw}"})
    assert used.status_code == 200
    async with session_factory() as session:
        key = await session.scalar(select(ApiKey))
        assert key is not None
        assert key.last_used_at is not None


async def test_webhook_bad_signature_is_401(client: AsyncClient, caplog: pytest.LogCaptureFixture) -> None:
    workspace_id = await _signup(client)
    payload = _payload("subscription.active", workspace_id)
    with _configured():
        missing = await client.post("/v1/billing/webhook", content=b"{}")
        old = await _post_webhook(
            client,
            payload,
            "msg_old",
            timestamp=str(int(time.time()) - 301),
        )
        wrong = await _post_webhook(client, payload, "msg_bad", signature="v1,bm90LXZhbGlk")
    assert missing.status_code == 401
    assert old.status_code == 401
    assert wrong.status_code == 401
    assert wrong.json() == {"detail": "Invalid webhook signature."}
    assert await _plan_code(workspace_id) == "free"
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(BillingEvent))
    assert count == 0
    assert _WEBHOOK_SECRET not in caplog.text
    assert "v1,bm90LXZhbGlk" not in caplog.text


async def test_webhook_active_switches_the_workspace_to_pro(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    with _configured():
        accepted = await _post_webhook(
            client,
            _payload("subscription.active", workspace_id),
            "msg_active",
        )
        listed = await client.get("/v1/billing")
    assert accepted.status_code == 200
    assert accepted.json() == {"received": True}
    assert await _plan_code(workspace_id) == "pro"
    body = listed.json()
    assert body["plan"]["code"] == "pro"
    assert body["plan"]["max_monitors"] == 100
    assert body["subscription"]["status"] == "active"
    assert body["subscription"]["interval"] == "month"
    assert body["subscription"]["cancel_at_period_end"] is False
    assert body["subscription"]["current_period_ends_at"].startswith("2026-12-21")
    assert "pdt_pro_month" not in listed.text
    assert "cus_123" not in listed.text
    async with session_factory() as session:
        row = await session.scalar(select(Subscription))
        assert row is not None
        assert row.dodo_customer_id == "cus_123"
        assert row.dodo_subscription_id == "sub_123"
        assert row.dodo_product_id == "pdt_pro_month"


async def test_duplicate_webhook_id_does_not_apply_twice(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    payload = _payload("subscription.active", workspace_id)
    with _configured():
        first = await _post_webhook(client, payload, "msg_once")
        assert first.status_code == 200
        async with session_factory() as session:
            workspace = await session.get(Workspace, workspace_id)
            assert workspace is not None
            free_id = await session.scalar(select(Plan.id).where(Plan.code == "free"))
            workspace.plan_id = free_id
            await session.commit()
        second = await _post_webhook(client, payload, "msg_once")
    assert second.status_code == 200
    assert await _plan_code(workspace_id) == "free"
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(BillingEvent))
    assert count == 1


async def test_metadata_plan_code_is_used_when_the_product_is_unknown(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    with _configured():
        accepted = await _post_webhook(
            client,
            _payload(
                "subscription.plan_changed",
                workspace_id,
                product_id="pdt_unknown",
                plan_code="agency",
                interval="year",
            ),
            "msg_meta",
        )
    assert accepted.status_code == 200
    assert await _plan_code(workspace_id) == "agency"
    async with session_factory() as session:
        row = await session.scalar(select(Subscription))
        assert row is not None
        assert row.interval == "year"


@pytest.mark.parametrize(
    "event_type",
    ["subscription.on_hold", "subscription.cancelled", "subscription.expired", "subscription.failed"],
)
async def test_terminal_webhook_returns_to_free_and_keeps_the_monitor(
    client: AsyncClient,
    event_type: str,
) -> None:
    workspace_id = await _signup(client, email=f"{event_type.split('.')[1]}@example.com")
    created = await client.post(
        "/v1/monitors",
        json={"name": "Nightly backup", "grace_period_seconds": 300, "schedule": _SCHEDULE},
    )
    assert created.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    status = event_type.split(".", 1)[1]
    with _configured():
        active = await _post_webhook(
            client,
            _payload("subscription.active", workspace_id),
            f"msg_active_{status}",
        )
        assert active.status_code == 200
        assert await _plan_code(workspace_id) == "pro"
        finished = await _post_webhook(
            client,
            _payload(event_type, workspace_id, status=status, cancel=False),
            f"msg_{status}",
        )
    assert finished.status_code == 200
    assert await _plan_code(workspace_id) == "free"
    assert await _monitor_count() == 1
    async with session_factory() as session:
        monitor = await session.get(Monitor, monitor_id)
        row = await session.scalar(select(Subscription))
        assert monitor is not None
        assert row is not None
        assert row.status == status


async def test_past_due_keeps_pro(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    with _configured():
        await _post_webhook(client, _payload("subscription.active", workspace_id), "msg_active")
        accepted = await _post_webhook(
            client,
            _payload("subscription.past_due", workspace_id, status="past_due"),
            "msg_due",
        )
    assert accepted.status_code == 200
    assert await _plan_code(workspace_id) == "pro"
    async with session_factory() as session:
        row = await session.scalar(select(Subscription))
        assert row is not None
        assert row.status == "past_due"


async def test_cancel_at_period_end_keeps_the_paid_plan(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    with _configured():
        await _post_webhook(client, _payload("subscription.active", workspace_id), "msg_active")
        accepted = await _post_webhook(
            client,
            _payload(
                "subscription.cancelled",
                workspace_id,
                status="active",
                cancel=True,
            ),
            "msg_cancel_later",
        )
    assert accepted.status_code == 200
    assert await _plan_code(workspace_id) == "pro"
    async with session_factory() as session:
        row = await session.scalar(select(Subscription))
        assert row is not None
        assert row.status == "active"
        assert row.cancel_at_period_end is True


async def test_same_product_is_400_and_a_different_product_changes_plan(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    fake = FakeDodo()
    _install(fake)
    with _configured():
        await _post_webhook(client, _payload("subscription.active", workspace_id), "msg_active")
        same = await client.post("/v1/billing/checkout", json={"plan": "pro", "interval": "month"})
        assert same.status_code == 400
        assert same.json() == _ALREADY_ACTIVE
        await _post_webhook(
            client,
            _payload("subscription.past_due", workspace_id, status="past_due"),
            "msg_due",
        )
        still = await client.post("/v1/billing/checkout", json={"plan": "pro", "interval": "month"})
        assert still.status_code == 400
        assert still.json() == _ALREADY_ACTIVE
        changed = await client.post(
            "/v1/billing/checkout",
            json={"plan": "agency", "interval": "year"},
        )
    assert changed.status_code == 200
    assert changed.json() == {"url": None}
    assert fake.checkouts == []
    assert fake.changes == [
        {
            "subscription_id": "sub_123",
            "product_id": "pdt_max_year",
            "quantity": 1,
            "proration_billing_mode": "prorated_immediately_keep_cycle",
        }
    ]
    assert await _plan_code(workspace_id) == "agency"
    async with session_factory() as session:
        workspace = await session.get(Workspace, workspace_id)
        assert workspace is not None
        plan = await session.get(Plan, workspace.plan_id)
        row = await session.scalar(select(Subscription))
        events = await session.scalar(select(func.count()).select_from(BillingEvent))
        assert row is not None
        assert row.dodo_product_id == "pdt_max_year"
        assert row.interval == "year"
        assert row.status == "past_due"
        assert events == 2
        assert plan is not None
        assert plan.name == "MAX"
        assert plan.code == "agency"


async def test_change_plan_failure_leaves_the_plan_on_pro(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    fake = FakeDodo(fail_change=True)
    _install(fake)
    with _configured():
        await _post_webhook(client, _payload("subscription.active", workspace_id), "msg_active")
        failed = await client.post(
            "/v1/billing/checkout",
            json={"plan": "agency", "interval": "year"},
        )
    assert failed.status_code == 502
    assert failed.json() == {"detail": "Billing provider request failed."}
    assert fake.checkouts == []
    assert fake.changes == []
    assert await _plan_code(workspace_id) == "pro"
    async with session_factory() as session:
        row = await session.scalar(select(Subscription))
        assert row is not None
        assert row.dodo_product_id == "pdt_pro_month"
        assert row.interval == "month"


async def test_checkout_reuses_a_stored_customer_after_cancel(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    fake = FakeDodo()
    _install(fake)
    with _configured():
        await _post_webhook(client, _payload("subscription.active", workspace_id), "msg_active")
        async with session_factory() as session:
            row = await session.scalar(select(Subscription))
            assert row is not None
            row.status = "cancelled"
            await session.commit()
        created = await client.post(
            "/v1/billing/checkout",
            json={"plan": "agency", "interval": "month"},
        )
    assert created.status_code == 200
    assert created.json() == {"url": _CHECKOUT_URL}
    assert fake.checkouts[0]["customer"] == {"customer_id": "cus_123"}
    assert await _plan_code(workspace_id) == "pro"


async def test_portal_requires_a_customer_then_returns_the_link(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    fake = FakeDodo()
    _install(fake)
    with _configured():
        missing = await client.post("/v1/billing/portal")
        assert missing.status_code == 400
        assert missing.json() == _NO_ACCOUNT
        await _post_webhook(client, _payload("subscription.active", workspace_id), "msg_active")
        opened = await client.post("/v1/billing/portal")
    assert opened.status_code == 200
    assert opened.json() == {"url": _PORTAL_URL}
    assert fake.portals == [
        {
            "customer_id": "cus_123",
            "return_url": "http://localhost:3000/settings/billing",
        }
    ]


async def test_portal_is_400_when_unconfigured(client: AsyncClient) -> None:
    await _signup(client)
    rejected = await client.post("/v1/billing/portal")
    assert rejected.status_code == 400
    assert rejected.json() == _NOT_CONFIGURED


async def test_unknown_workspace_stores_the_webhook_and_changes_no_plan(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    unknown = uuid.uuid4()
    with _configured():
        accepted = await _post_webhook(
            client,
            _payload("subscription.active", unknown),
            "msg_unknown",
        )
    assert accepted.status_code == 200
    assert await _plan_code(workspace_id) == "free"
    async with session_factory() as session:
        event = await session.scalar(select(BillingEvent))
        count = await session.scalar(select(func.count()).select_from(Subscription))
        assert event is not None
        assert event.webhook_id == "msg_unknown"
        assert event.workspace_id == unknown
        assert count == 0


def test_raw_webhook_secret_verifies_without_the_prefix() -> None:
    body = b'{"type":"subscription.active"}'
    stamp = str(int(time.time()))
    signature = _sign(body, webhook_id="msg_raw", timestamp=stamp, secret=_RAW_SECRET)
    assert verify_webhook(
        secret=_RAW_SECRET,
        webhook_id="msg_raw",
        webhook_timestamp=stamp,
        body=body,
        signature_header=f"v1,bm90LXRoaXM= {signature}",
        now=datetime.now(UTC),
    )
    assert verify_webhook(
        secret=_WEBHOOK_SECRET,
        webhook_id="msg_raw",
        webhook_timestamp=stamp,
        body=body,
        signature_header=signature,
        now=datetime.now(UTC),
    ) is False


async def test_confirm_active_subscription_moves_free_to_pro(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    fake = FakeDodo()
    fake.subscription = _dodo_subscription(workspace_id)
    _install(fake)
    with _configured():
        confirmed = await client.post(
            "/v1/billing/confirm",
            json={"subscription_id": "sub_123"},
        )
        listed = await client.get("/v1/billing")
    assert confirmed.status_code == 200
    assert confirmed.json()["plan"]["code"] == "pro"
    assert confirmed.json() == listed.json()
    assert await _plan_code(workspace_id) == "pro"
    body = confirmed.json()
    assert body["subscription"]["status"] == "active"
    assert body["subscription"]["interval"] == "month"
    assert body["subscription"]["cancel_at_period_end"] is False
    assert body["subscription"]["current_period_ends_at"].startswith("2026-12-21")
    assert "pdt_pro_month" not in confirmed.text
    assert "cus_123" not in confirmed.text
    assert "sub_123" not in confirmed.text
    assert fake.retrieved == ["sub_123"]
    async with session_factory() as session:
        row = await session.scalar(select(Subscription))
        assert row is not None
        assert row.workspace_id == workspace_id
        assert row.dodo_subscription_id == "sub_123"
        assert row.dodo_product_id == "pdt_pro_month"
        assert row.dodo_customer_id == "cus_123"
        assert row.status == "active"
        assert row.interval == "month"
        assert row.cancel_at_period_end is False


async def test_confirm_rejects_another_workspaces_subscription(client: AsyncClient) -> None:
    owner = await _signup(client)
    other = await _signup(client, email="grace@example.com")
    fake = FakeDodo()
    fake.subscription = _dodo_subscription(owner)
    _install(fake)
    with _configured():
        denied = await client.post(
            "/v1/billing/confirm",
            json={"subscription_id": "sub_123"},
        )
    assert denied.status_code == 404
    assert denied.json() == _SUBSCRIPTION_MISSING
    assert fake.retrieved == ["sub_123"]
    assert await _plan_code(owner) == "free"
    assert await _plan_code(other) == "free"
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Subscription)) == 0


async def test_confirm_missing_workspace_and_unknown_subscription_change_nothing(
    client: AsyncClient,
) -> None:
    workspace_id = await _signup(client)
    fake = FakeDodo()
    fake.subscription = _dodo_subscription(None)
    _install(fake)
    with _configured():
        missing_workspace = await client.post(
            "/v1/billing/confirm",
            json={"subscription_id": "sub_123"},
        )
        fake.subscription = None
        unknown = await client.post(
            "/v1/billing/confirm",
            json={"subscription_id": "sub_missing"},
        )
    assert missing_workspace.status_code == 404
    assert missing_workspace.json() == _SUBSCRIPTION_MISSING
    assert unknown.status_code == 404
    assert unknown.json() == _SUBSCRIPTION_MISSING
    assert await _plan_code(workspace_id) == "free"
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Subscription)) == 0


async def test_confirm_non_active_status_stays_free(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    fake = FakeDodo()
    fake.subscription = _dodo_subscription(workspace_id, status="pending")
    _install(fake)
    with _configured():
        confirmed = await client.post(
            "/v1/billing/confirm?status=active",
            json={"subscription_id": "sub_123"},
        )
    assert confirmed.status_code == 200
    assert confirmed.json()["plan"]["code"] == "free"
    assert confirmed.json()["subscription"] is None
    assert await _plan_code(workspace_id) == "free"
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Subscription)) == 0


async def test_confirm_member_is_403(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    async with session_factory() as session:
        membership = await session.scalar(
            select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id)
        )
        assert membership is not None
        membership.role = MemberRole.MEMBER.value
        await session.commit()
    fake = FakeDodo()
    fake.subscription = _dodo_subscription(workspace_id)
    _install(fake)
    with _configured():
        denied = await client.post(
            "/v1/billing/confirm",
            json={"subscription_id": "sub_123"},
        )
    assert denied.status_code == 403
    assert denied.json() == {"detail": "Only an owner can change billing."}
    assert fake.retrieved == []
    assert await _plan_code(workspace_id) == "free"


async def test_confirm_bearer_key_is_403(client: AsyncClient) -> None:
    workspace_id = await _signup(client)
    created = await client.post("/v1/api-keys", json={"name": "CI"})
    assert created.status_code == 201
    raw = created.json()["key"]
    fake = FakeDodo()
    fake.subscription = _dodo_subscription(workspace_id)
    _install(fake)
    with _configured():
        denied = await client.post(
            "/v1/billing/confirm",
            json={"subscription_id": "sub_123"},
            headers={"Authorization": f"Bearer {raw}"},
        )
    assert denied.status_code == 403
    assert denied.json() == {"detail": "Billing requires a signed-in session."}
    assert fake.retrieved == []
    assert await _plan_code(workspace_id) == "free"
    async with session_factory() as session:
        key = await session.scalar(select(ApiKey))
        assert key is not None
        assert key.last_used_at is None


async def test_confirm_rejects_a_blank_or_extra_body(client: AsyncClient) -> None:
    await _signup(client)
    fake = FakeDodo()
    _install(fake)
    with _configured():
        for body in (
            {},
            {"subscription_id": ""},
            {"subscription_id": "   "},
            {"subscription_id": 12},
            {"subscription_id": "sub_123", "status": "active"},
        ):
            rejected = await client.post("/v1/billing/confirm", json=body)
            assert rejected.status_code == 422
    assert fake.retrieved == []


async def test_confirm_is_400_when_unconfigured_and_502_when_dodo_fails(
    client: AsyncClient,
) -> None:
    workspace_id = await _signup(client)
    fake = FakeDodo()
    fake.subscription = _dodo_subscription(workspace_id)
    _install(fake)
    unconfigured = await client.post(
        "/v1/billing/confirm",
        json={"subscription_id": "sub_123"},
    )
    assert unconfigured.status_code == 400
    assert unconfigured.json() == _NOT_CONFIGURED
    assert fake.retrieved == []
    fake.retrieve_error = BillingProviderError()
    with _configured():
        failed = await client.post(
            "/v1/billing/confirm",
            json={"subscription_id": "sub_123"},
        )
    assert failed.status_code == 502
    assert failed.json() == _PROVIDER_FAILED
    assert await _plan_code(workspace_id) == "free"
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Subscription)) == 0


async def test_dodo_client_posts_the_documented_test_paths() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/checkouts"):
            return httpx.Response(200, json={"checkout_url": _CHECKOUT_URL})
        if request.url.path.endswith("/change-plan"):
            return httpx.Response(200, json={"payment_id": None})
        return httpx.Response(200, json={"link": _PORTAL_URL})

    client = HttpxDodoClient(
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with _configured():
        checkout_url = await client.create_checkout({"product_cart": [{"product_id": "pdt_pro_month", "quantity": 1}]})
        await client.change_plan(
            "sub_123",
            {
                "product_id": "pdt_max_year",
                "quantity": 1,
                "proration_billing_mode": "prorated_immediately_keep_cycle",
            },
        )
        portal_url = await client.create_portal_session("cus_123", "http://localhost:3000/settings/billing")
    assert checkout_url == _CHECKOUT_URL
    assert portal_url == _PORTAL_URL
    assert [str(request.url) for request in seen] == [
        "https://test.dodopayments.com/checkouts",
        "https://test.dodopayments.com/subscriptions/sub_123/change-plan",
        "https://test.dodopayments.com/customers/cus_123/customer-portal/session?return_url=http%3A%2F%2Flocalhost%3A3000%2Fsettings%2Fbilling",
    ]
    assert seen[0].headers["authorization"] == f"Bearer {_API_KEY}"
    assert json.loads(seen[1].content)["proration_billing_mode"] == "prorated_immediately_keep_cycle"


async def test_dodo_client_gets_the_subscription() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/subscriptions/sub_missing":
            return httpx.Response(404, json={"message": "nope"})
        if request.url.path == "/subscriptions/sub_broken":
            return httpx.Response(500, json={"message": "nope"})
        return httpx.Response(
            200,
            json={
                "subscription_id": "sub_123",
                "status": "active",
                "product_id": "pdt_pro_month",
            },
        )

    client = HttpxDodoClient(
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with _configured():
        payload = await client.retrieve_subscription("sub_123")
        with pytest.raises(SubscriptionNotFound) as missing:
            await client.retrieve_subscription("sub_missing")
        with pytest.raises(BillingProviderError) as failed:
            await client.retrieve_subscription("sub_broken")
    assert payload["subscription_id"] == "sub_123"
    assert str(missing.value) == "Subscription not found."
    assert str(failed.value) == "Billing provider request failed."
    assert "nope" not in str(missing.value)
    assert "nope" not in str(failed.value)
    assert [request.method for request in seen] == ["GET", "GET", "GET"]
    assert [str(request.url) for request in seen] == [
        "https://test.dodopayments.com/subscriptions/sub_123",
        "https://test.dodopayments.com/subscriptions/sub_missing",
        "https://test.dodopayments.com/subscriptions/sub_broken",
    ]
    assert seen[0].headers["authorization"] == f"Bearer {_API_KEY}"


async def test_live_host_is_not_called() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/checkouts"):
            return httpx.Response(
                200,
                json={"checkout_url": "https://live.dodopayments.com/checkout/session_live"},
            )
        return httpx.Response(
            200,
            json={"subscription_id": "sub_123", "status": "active", "product_id": "pdt_pro_month"},
        )

    client = HttpxDodoClient(
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with _configured(dodo_payments_base_url="https://live.dodopayments.com"):
        checkout_url = await client.create_checkout(
            {"product_cart": [{"product_id": "pdt_pro_month", "quantity": 1}]}
        )
        payload = await client.retrieve_subscription("sub_123")
    with _configured(dodo_payments_base_url="  https://live.dodopayments.com/  "):
        await client.create_checkout(
            {"product_cart": [{"product_id": "pdt_pro_month", "quantity": 1}]}
        )
    assert checkout_url == "https://live.dodopayments.com/checkout/session_live"
    assert payload["subscription_id"] == "sub_123"
    assert [str(request.url) for request in seen] == [
        "https://live.dodopayments.com/checkouts",
        "https://live.dodopayments.com/subscriptions/sub_123",
        "https://live.dodopayments.com/checkouts",
    ]

    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Dodo was called at {request.url}")

    blocked = HttpxDodoClient(
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    )
    for base_url in (
        "https://example.com",
        "https://live.dodopayments.com.evil.example",
        "https://not-live.dodopayments.com",
    ):
        with _configured(dodo_payments_base_url=base_url):
            with pytest.raises(BillingNotConfigured):
                await blocked.create_checkout(
                    {"product_cart": [{"product_id": "pdt_pro_month", "quantity": 1}]}
                )
            with pytest.raises(BillingNotConfigured):
                await blocked.retrieve_subscription("sub_123")


def test_settings_repr_hides_dodo_secrets() -> None:
    with _configured():
        dumped = repr(settings)
    assert _API_KEY not in dumped
    assert _WEBHOOK_SECRET not in dumped


async def test_downgrade_restores_the_previous_free_plan_and_keeps_the_monitor(
    client: AsyncClient,
) -> None:
    workspace_id = await _signup(client)
    created = await client.post(
        "/v1/monitors",
        json={"name": "Nightly backup", "grace_period_seconds": 300, "schedule": _SCHEDULE},
    )
    assert created.status_code == 201
    monitor_id = uuid.UUID(created.json()["id"])
    async with session_factory() as session:
        workspace = await session.get(Workspace, workspace_id)
        pro_id = await session.scalar(select(Plan.id).where(Plan.code == "pro"))
        assert workspace is not None
        assert pro_id is not None
        workspace.plan_id = pro_id
        await session.commit()
    async with session_factory() as session:
        agency = await session.scalar(select(Plan).where(Plan.code == "agency"))
        assert agency is not None
        assert agency.name == "MAX"
    try:
        _run_alembic("downgrade", "e2b7c4a91d58")
        async with session_factory() as session:
            agency = await session.scalar(select(Plan).where(Plan.code == "agency"))
            monitor = await session.get(Monitor, monitor_id)
            assert agency is not None
            assert agency.code == "agency"
            assert agency.name == "Agency"
            assert monitor is not None
        _run_alembic("downgrade", "c7a2e9d14f63")
        async with session_factory() as session:
            codes = set(await session.scalars(select(Plan.code)))
            free = await session.scalar(select(Plan).where(Plan.code == "free"))
            workspace = await session.get(Workspace, workspace_id)
            monitor = await session.get(Monitor, monitor_id)
            subscriptions = await session.scalar(text("SELECT to_regclass('public.subscriptions')"))
            events = await session.scalar(text("SELECT to_regclass('public.billing_events')"))
            assert codes == {"free"}
            assert free is not None
            assert free.history_retention_days == 30
            assert list(free.allowed_channels) == _PAID
            assert workspace is not None
            assert workspace.plan_id == free.id
            assert monitor is not None
            assert subscriptions is None
            assert events is None
    finally:
        _run_alembic("upgrade", "head")
        await engine.dispose()
    assert await _plan_code(workspace_id) == "free"
    assert await _monitor_count() == 1
    async with session_factory() as session:
        codes = set(await session.scalars(select(Plan.code)))
        free = await session.scalar(select(Plan).where(Plan.code == "free"))
        agency = await session.scalar(select(Plan).where(Plan.code == "agency"))
        assert codes == {"agency", "free", "pro"}
        assert free is not None
        assert agency is not None
        assert agency.code == "agency"
        assert agency.name == "MAX"
        assert free.history_retention_days == 14
        assert list(free.allowed_channels) == _FREE
