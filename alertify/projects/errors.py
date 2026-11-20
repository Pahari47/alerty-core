"""Project failures a route can turn into an HTTP response."""


class ProjectNotFound(Exception):
    """No project with this id exists in the caller's workspace."""

    def __init__(self) -> None:
        super().__init__("Project not found")


class InvalidProject(Exception):
    """A project name is not acceptable."""


class ProjectNotEmpty(Exception):
    """The project still has monitors, so it cannot be deleted."""

    def __init__(self) -> None:
        super().__init__("Move or delete this project's monitors first")
