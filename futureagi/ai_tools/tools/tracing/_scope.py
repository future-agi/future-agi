"""Which traces the tracing tools may reach for a caller, and when they may write.

``Trace`` carries no workspace of its own, so the model manager's automatic
workspace filter never applies to it. The scope goes through the trace's
project, with the rule the trace pages use: the caller's organization and,
within it, the caller's workspace. A default workspace also covers the
organization's projects that sit in no workspace or in another default
workspace; any other workspace covers only its own projects.

Every tracing tool that stores, changes or sends anything checks
``write_refusal`` before mutating state (at entry for alert-rule tools, or
after verifying the target trace is in scope for finding/score tools): the
caller writes only with write access to the context's workspace.
"""

from __future__ import annotations

from types import SimpleNamespace

from django.db.models import Q

from ai_tools.base import ToolContext, ToolResult


def caller_reads_organization_without_workspace(context: ToolContext | None) -> bool:
    """Whether ``context`` may read organization projects when it has no workspace.

    Only an organization Admin or Owner (per ``User.has_global_workspace_access``
    against ``context.organization``) keeps organization-wide project scope
    without a workspace; members, viewers, workspace admins, removed members,
    and contexts without an authenticated user match no projects.
    """
    if context is None or context.organization is None:
        return False
    user = context.user
    if user is None or getattr(user, "is_authenticated", False) is not True:
        return False
    has_global = getattr(user, "has_global_workspace_access", None)
    if not callable(has_global):
        return False
    return bool(has_global(context.organization))


def project_scope_q(context: ToolContext, project_prefix: str = "project__") -> Q:
    """Rows whose project the caller of ``context`` may reach.

    Built by ``tracer.utils.workspace_scope.project_workspace_scope_q``, the
    helper behind the trace pages. With a workspace, only the context's own
    workspace narrows the scope. With no workspace, an organization Admin or
    Owner keeps the organization; any other caller matches no project rows.
    """
    from tfc.utils.base_viewset import no_rows_q
    from tracer.utils.workspace_scope import project_workspace_scope_q

    if context.organization is None:
        return no_rows_q()
    if context.workspace is None and not caller_reads_organization_without_workspace(
        context
    ):
        return no_rows_q()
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
    read. A context with no workspace writes nothing. Alert-rule tools call
    this at entry; trace-writing tools call it after confirming the target
    trace is in scope and before their first change.
    """
    user = context.user
    workspace = context.workspace
    if user is None or workspace is None or not user.can_write_to_workspace(workspace):
        return ToolResult.permission_denied("Workspace write access is required.")
    return None
