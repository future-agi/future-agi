"""Which traces the tracing tools may reach for a caller.

``Trace`` carries no workspace of its own, so the model manager's automatic
workspace filter never applies to it. The scope goes through the trace's
project, with the rule the trace pages use: the caller's organization and,
within it, the caller's workspace. A default workspace also covers the
organization's projects that sit in no workspace or in another default
workspace; any other workspace covers only its own projects.
"""

from __future__ import annotations

from types import SimpleNamespace

from django.db.models import Q

from ai_tools.base import ToolContext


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
