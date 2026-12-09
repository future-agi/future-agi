"""Which traces the tracing tools may reach for a caller.

``Trace`` carries no workspace of its own, so the model manager's automatic
workspace filter never applies to it. The scope goes through the trace's
project, with the rule the trace pages use: the caller's organization and,
within it, the caller's workspace. A default workspace also covers the
organization's projects that sit in no workspace or in another default
workspace; any other workspace covers only its own projects.
"""

from __future__ import annotations

from django.db.models import Q

from ai_tools.base import ToolContext


def project_scope_q(context: ToolContext, project_prefix: str = "project__") -> Q:
    """Use the tool's resolved workspace and the trace pages' organization rule."""
    from tracer.utils.workspace_scope import resolved_project_scope_q

    scope: Q = resolved_project_scope_q(context, project_prefix=project_prefix)
    return scope
