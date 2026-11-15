"""Plan failures a route can turn into an HTTP response."""


class PlanLimit(Exception):
    """The workspace plan rejects this action.

    ``str(self)`` names the kind of limit and the number or channel type from
    the plan row. It is safe to return as an HTTP 400 detail.
    """


class MissingDefaultPlan(Exception):
    """The catalog has no default plan, so a workspace cannot be created."""

    def __init__(self) -> None:
        super().__init__("No default plan is configured.")
