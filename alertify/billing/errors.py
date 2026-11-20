"""Billing failures a route can turn into an HTTP response."""


class BillingNotConfigured(Exception):
    """Checkout or the portal was called before Dodo test mode is set up."""

    def __init__(self) -> None:
        super().__init__("Billing is not configured.")


class PlanAlreadyActive(Exception):
    """The workspace already has this Dodo product on an open subscription."""

    def __init__(self) -> None:
        super().__init__("This plan is already active.")


class NoBillingAccount(Exception):
    """The portal needs a Dodo customer id and this workspace has none."""

    def __init__(self) -> None:
        super().__init__("No billing account yet.")


class BillingProviderError(Exception):
    """Dodo did not accept the call. The message has no key and no body."""

    def __init__(self) -> None:
        super().__init__("Billing provider request failed.")


class SubscriptionNotFound(Exception):
    """The subscription is missing, or it does not belong to this workspace."""

    def __init__(self) -> None:
        super().__init__("Subscription not found.")
