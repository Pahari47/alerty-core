"""Workspace projects that group monitors."""

from alertify.projects.errors import InvalidProject, ProjectNotEmpty, ProjectNotFound
from alertify.projects.service import (
    create_project,
    delete_project,
    list_projects,
    rename_project,
)

__all__ = [
    "InvalidProject",
    "ProjectNotEmpty",
    "ProjectNotFound",
    "create_project",
    "delete_project",
    "list_projects",
    "rename_project",
]
