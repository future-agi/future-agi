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


def resolve_trace_project(
    trace_id,
    context: ToolContext,
    *,
    analysis_id=None,
):
    """Resolve ``(pg_trace_or_none, project)`` within the caller's authorized project scope.

    Checks PostgreSQL ``Trace`` first for legacy traces, then falls back to the
    ClickHouse root span filtered strictly to the caller's in-scope projects so
    collector-ingested (ClickHouse-only) traces are readable and writable
    without weakening project/workspace isolation.
    """
    from tracer.models.project import Project
    from tracer.models.trace import Trace
    from tracer.models.trace_error_analysis import TraceErrorAnalysis
    from tracer.services.clickhouse.v2 import get_reader

    trace = (
        Trace.objects.select_related("project")
        .filter(project_scope_q(context), id=trace_id)
        .first()
    )
    if trace is not None:
        return trace, trace.project

    scoped_project_ids: list[str] = [
        str(pk)
        for pk in Project.no_workspace_objects.filter(
            project_scope_q(context, project_prefix="")
        ).values_list("id", flat=True)
    ]
    if not scoped_project_ids:
        return None, None

    pinned_project_id = None
    if analysis_id:
        analysis = TraceErrorAnalysis.objects.filter(
            id=analysis_id,
            trace_id=trace_id,
            project_id__in=scoped_project_ids,
        ).first()
        if analysis is not None:
            pinned_project_id = str(analysis.project_id)

    with get_reader() as reader:
        root = None
        if pinned_project_id is not None:
            roots = reader.root_ids_by_trace_ids(
                [str(trace_id)], project_ids=[pinned_project_id]
            )
            root = roots.get(str(trace_id))
        if root is None:
            roots = reader.root_ids_by_trace_ids(
                [str(trace_id)], project_ids=scoped_project_ids
            )
            root = roots.get(str(trace_id))

    project_id = root[1] if root else None
    if not project_id:
        return None, None

    project = Project.no_workspace_objects.filter(
        project_scope_q(context, project_prefix=""), id=project_id
    ).first()
    if project is None:
        return None, None
    return None, project
