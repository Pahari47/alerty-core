"""Workspace projects that group monitors."""

from alertify.projects.errors import InvalidProject, ProjectNotFound
from alertify.projects.service import (
    create_project,
    delete_project,
    list_projects,
    ping_keys_for_projects,
    rename_project,
)

__all__ = [
    "InvalidProject",
    "ProjectNotFound",
    "create_project",
    "delete_project",
    "list_projects",
    "ping_keys_for_projects",
    "rename_project",
]
