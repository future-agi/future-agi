"""Shared caller scope for Falcon discovery and delegated tool execution."""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, cast

from ai_tools.base import ToolContext
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_user,
    get_current_workspace,
    set_workspace_context,
    workspace_context,
)

_background_analysis = ContextVar("falcon_background_analysis", default=None)


def _set_require_workspace() -> None:
    import inspect

    from tfc.middleware import workspace_context as wc

    params = inspect.signature(set_workspace_context).parameters
    if "require_workspace" in params:
        cast(Any, set_workspace_context)(require_workspace=True)
        return
    if "no_workspace_access" in params:
        cast(Any, set_workspace_context)(no_workspace_access=True)
        return
    flag = getattr(wc, "_workspace_scope_required", None)
    if flag is not None:
        flag.set(True)


def current_tool_context():
    """Carry an authenticated caller into nested synchronous tool dispatch."""
    ctx = ToolContext(
        get_current_user(),
        get_current_organization(),
        get_current_workspace(),
    )
    cast(Any, ctx).background_analysis = _background_analysis.get()
    return ctx


@contextmanager
def authenticated_tool_scope(context):
    """Bind even an empty landing, inside the executing thread, then restore it."""
    from tfc.middleware import workspace_context as wc

    prev_workspace = get_current_workspace()
    prev_org = get_current_organization()
    prev_user = get_current_user()
    req_var = getattr(wc, "_workspace_scope_required", None)
    prev_req = req_var.get() if req_var is not None else None
    no_ws_var = getattr(wc, "_no_workspace_access", None)
    prev_no_ws = no_ws_var.get() if no_ws_var is not None else None
    try:
        with workspace_context(
            context.workspace, context.organization, getattr(context, "user", None)
        ):
            _set_require_workspace()
            token = _background_analysis.set(
                getattr(context, "background_analysis", None)
            )
            try:
                yield
            finally:
                _background_analysis.reset(token)
    finally:
        if prev_workspace is not None or prev_org is not None or prev_user is not None:
            set_workspace_context(
                workspace=prev_workspace,
                organization=prev_org,
                user=prev_user,
            )
        if req_var is not None and prev_req is not None:
            req_var.set(prev_req)
        if no_ws_var is not None and prev_no_ws is not None:
            no_ws_var.set(prev_no_ws)


def workspace_access_allowed(context, workspace):
    """Use the canonical access check against current workspace/membership rows."""
    from accounts.models.user import User
    from accounts.models.workspace import Workspace
    from sockets.org_scope import organization_membership_is_active

    if (
        getattr(context, "user", None) is None
        or context.organization is None
        or workspace is None
    ):
        return False
    live_user = User.objects.filter(pk=context.user.pk, is_active=True).first()
    if live_user is None:
        return False
    if not organization_membership_is_active(live_user.pk, context.organization.pk):
        return False
    current = Workspace.no_workspace_objects.filter(
        pk=workspace.pk,
        organization=context.organization,
        is_active=True,
        deleted=False,
    ).first()
    return current is not None and live_user.can_access_workspace(current)


def connector_access_allowed(connector, context, *, match_workspace: bool = False):
    """Discovery and every dispatch share the same live workspace decision."""
    if (
        context.workspace is None
        or context.organization is None
        or connector.organization_id != context.organization.pk
        or not connector.is_active
        or not connector.is_verified
    ):
        return False
    if not workspace_access_allowed(context, context.workspace):
        return False
    if connector.workspace_id is not None:
        if match_workspace and connector.workspace_id != context.workspace.pk:
            return False
        if connector.workspace_id != context.workspace.pk:
            return workspace_access_allowed(context, connector.workspace)
    return True


def accessible_connectors(context):
    """An absent caller or landing offers no external connector metadata."""
    from ee.falcon_ai.models import MCPConnector

    with authenticated_tool_scope(context):
        if context.user is None or context.organization is None:
            return []
        connectors = MCPConnector.objects.filter(
            organization=context.organization, is_active=True, is_verified=True
        ).select_related("workspace__organization")
        return [
            c
            for c in connectors
            if connector_access_allowed(c, context, match_workspace=True)
        ]


def connector_for_execution(connector_id, tool_name, context):
    """Re-fetch a cached wrapper's connector and re-check access before I/O."""
    from ee.falcon_ai.models import MCPConnector

    guard = getattr(context, "background_analysis", None)
    if guard is not None:
        context = guard.check()
    with authenticated_tool_scope(context):
        connector = (
            MCPConnector.no_workspace_objects.select_related("workspace__organization")
            .filter(pk=connector_id)
            .first()
        )
        if connector is None or not connector_access_allowed(connector, context):
            if guard is not None:
                guard.abort()
            return None
        enabled = connector.enabled_tool_names or []
        discovered = connector.discovered_tools or []
        if (enabled and tool_name not in enabled) or not any(
            schema.get("name") == tool_name for schema in discovered
        ):
            if guard is not None:
                guard.abort()
            return None
        if guard is not None:
            guard.connectors.add((connector_id, tool_name))
        return connector
