"""Monitor failures a route can turn into an HTTP response."""


class MonitorNotFound(Exception):
    """No monitor with this id exists in the caller's workspace."""

    def __init__(self) -> None:
        super().__init__("Monitor not found")


class ProjectNotFound(Exception):
    """No project with this id exists in the caller's workspace."""

    def __init__(self) -> None:
        super().__init__("Project not found")


class InvalidMonitor(Exception):
    """A name, tag, or other monitor field is not acceptable."""


class MonitorConflict(Exception):
    """Pause or resume does not apply to the monitor's current status."""


class SlugConflict(Exception):
    """This workspace already has a monitor with this slug."""

    def __init__(self) -> None:
        super().__init__("Slug already exists")
