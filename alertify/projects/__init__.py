"""Workspace projects that group monitors."""

from alertify.projects.errors import InvalidProject, ProjectNotEmpty, ProjectNotFound
from alertify.projects.service import (
    ProjectMonitor,
    create_project,
    delete_project,
    list_projects,
    monitors_for_projects,
    project_names,
    rename_project,
)

__all__ = [
    "InvalidProject",
    "ProjectMonitor",
    "ProjectNotEmpty",
    "ProjectNotFound",
    "create_project",
    "delete_project",
    "list_projects",
    "monitors_for_projects",
    "project_names",
    "rename_project",
]
