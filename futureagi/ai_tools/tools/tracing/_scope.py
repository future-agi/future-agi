"""Which traces the tracing tools may reach for a caller, and when they may write.

``Trace`` carries no workspace of its own, so the model manager's automatic
workspace filter never applies to it. The scope goes through the trace's
project, with the rule the trace pages use: the caller's organization and,
within it, the caller's workspace. A default workspace also covers the
organization's projects that sit in no workspace or in another default
workspace; any other workspace covers only its own projects.

Every tracing tool that stores, changes or sends anything first asks
``write_refusal``: the caller writes only with write access to the context's
workspace.
"""

from __future__ import annotations

from types import SimpleNamespace

from django.db.models import Q

from ai_tools.base import ToolContext, ToolResult


def project_scope_q(context: ToolContext, project_prefix: str = "project__") -> Q:
    """Rows whose project the caller of ``context`` may reach.

    Built by ``tracer.utils.workspace_scope.project_workspace_scope_q``, the
    helper behind the trace pages. Only the context's own workspace narrows
    the scope; with no workspace it is the organization, as on those pages.
    """
    from tracer.utils.workspace_scope import project_workspace_scope_q

    caller = SimpleNamespace(
        organization=context.organization, workspace=context.workspace
    )
    scope: Q = project_workspace_scope_q(caller, project_prefix=project_prefix)
    return scope


def write_refusal(context: ToolContext) -> ToolResult | None:
    """The refusal for a write by the caller of ``context``, or None.

    A write needs a user and a workspace on the context, and
    ``User.can_write_to_workspace`` must allow that user to write to that
    workspace: workspace members and admins write, workspace viewers only
    read. A context with no workspace writes nothing. Tools call this after
    resolving what they would write to and before their first change.
    """
    user = context.user
    workspace = context.workspace
    if user is None or workspace is None or not user.can_write_to_workspace(workspace):
        return ToolResult.permission_denied("Workspace write access is required.")
    return None
