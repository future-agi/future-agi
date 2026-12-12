"""Workspace-scoped permission classes for workspace settings as code.

Never trusts ``request.data["workspace_id"]`` or raw client headers. Always checks
the server-resolved ``request.workspace`` and, for plan application, ``plan.workspace``.
"""

from __future__ import annotations

from typing import Any

from rest_framework.permissions import BasePermission

from tfc.constants.levels import Level
from tfc.permissions.utils import get_effective_workspace_level


def can_read_workspace_settings(user: Any, workspace: Any) -> bool:
    """Return True if ``user`` has at least Workspace Viewer access in ``workspace``."""
    if not user or not user.is_authenticated or workspace is None:
        return False
    level = get_effective_workspace_level(
        user,
        workspace.id,
        organization=workspace.organization,
    )
    return level is not None and level >= Level.WORKSPACE_VIEWER


def can_apply_workspace_settings(user: Any, workspace: Any) -> bool:
    """Return True if ``user`` is Workspace Admin in ``workspace`` or Org Admin+."""
    if not user or not user.is_authenticated or workspace is None:
        return False
    level = get_effective_workspace_level(
        user,
        workspace.id,
        organization=workspace.organization,
    )
    return level is not None and level >= Level.WORKSPACE_ADMIN


class HasWorkspaceContext(BasePermission):
    """Require a server-resolved workspace that the caller can at least read."""

    message = "Workspace access is required."

    def has_permission(self, request, view) -> bool:
        workspace = getattr(request, "workspace", None)
        return can_read_workspace_settings(request.user, workspace)


class CanApplyWorkspaceSettings(BasePermission):
    """Require Workspace Admin in the resolved plan's workspace (or Org Admin+).

    Checks ``request.workspace`` at view entry and ``plan.workspace`` via
    ``has_object_permission`` — never reads ``request.data["workspace_id"]``.
    """

    message = "Workspace admin or organization admin access is required to apply settings plans."

    def has_permission(self, request, view) -> bool:
        workspace = getattr(request, "workspace", None)
        return can_apply_workspace_settings(request.user, workspace)

    def has_object_permission(self, request, view, obj) -> bool:
        plan_workspace = getattr(obj, "workspace", None)
        return can_apply_workspace_settings(request.user, plan_workspace)
