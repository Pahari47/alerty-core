"""Fixed dashboard prices and the four test-mode product ids.

The ids come from settings. This module does not return them to a route.
"""

from dataclasses import dataclass

from alertify.config import settings

_ALLOWED_BASE_URLS = frozenset(
    {
        "https://test.dodopayments.com",
        "https://live.dodopayments.com",
    }
)

_PAID = ("pro", "agency")
PUBLIC_PLAN_CODES = ("free", "pro", "agency")
_CURRENCY = "USD"


@dataclass(frozen=True)
class Offer:
    plan: str
    interval: str
    amount_cents: int
    currency: str
    product_id: str

    @property
    def configured(self) -> bool:
        return api_key_set() and bool(self.product_id.strip())


def offers() -> tuple[Offer, ...]:
    """Pro and MAX, month then year. Amounts are US cents. MAX's code is agency."""
    return (
        Offer("pro", "month", 1600, _CURRENCY, settings.dodo_product_pro_monthly),
        Offer("pro", "year", 16000, _CURRENCY, settings.dodo_product_pro_yearly),
        Offer("agency", "month", 3900, _CURRENCY, settings.dodo_product_max_monthly),
        Offer("agency", "year", 39000, _CURRENCY, settings.dodo_product_max_yearly),
    )


def display_amounts(plan: str) -> tuple[int, int, str]:
    """Monthly cents, yearly cents, and currency for a public plan card.

    Free is not an offer. It is 0 and 0 in USD. Paid amounts come from the
    fixed offers. The agency code is the MAX card.
    """
    monthly = 0
    yearly = 0
    for offer in offers():
        if offer.plan != plan:
            continue
        if offer.interval == "month":
            monthly = offer.amount_cents
        elif offer.interval == "year":
            yearly = offer.amount_cents
    return monthly, yearly, _CURRENCY


def api_key_set() -> bool:
    return bool(settings.dodo_payments_api_key.strip())


def billing_configured() -> bool:
    """True only when the API key and all four product ids are non-blank."""
    return api_key_set() and all(offer.product_id.strip() for offer in offers())


def calls_allowed() -> bool:
    """Checkout and the portal run only for the test or live host."""
    return billing_configured() and dodo_base_url() is not None


def dodo_base_url() -> str | None:
    """The test or live host, or None when the setting points somewhere else."""
    base = settings.dodo_payments_base_url.strip().rstrip("/")
    if base not in _ALLOWED_BASE_URLS:
        return None
    return base


def product_id_for(plan: str, interval: str) -> str:
    for offer in offers():
        if offer.plan == plan and offer.interval == interval:
            return offer.product_id.strip()
    return ""


def plan_for_product(product_id: str) -> tuple[str, str] | None:
    cleaned = product_id.strip()
    if not cleaned:
        return None
    for offer in offers():
        if offer.product_id.strip() == cleaned:
            return offer.plan, offer.interval
    return None


def paid_plan_code(value: object) -> str | None:
    if isinstance(value, str) and value in _PAID:
        return value
    return None
