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
from typing import TYPE_CHECKING, Any

from django.db.models import Q

from ai_tools.base import ToolContext, ToolResult

if TYPE_CHECKING:
    from tracer.models.project import Project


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


def find_trace_project(
    reader: Any, trace_id: str, project_ids: list[str]
) -> tuple[str | None, bool]:
    """``(project_id, rooted)``: the project among ``project_ids`` that holds a
    ClickHouse trace, ``None`` where none does, and whether its root span
    decided it.

    A trace with no stored root (its root is still running, or its first span
    continues a caller that is not traced) is placed by its newest live span,
    as the trace page places it.
    """
    roots = reader.root_ids_by_trace_ids([trace_id], project_ids=project_ids)
    root = roots.get(trace_id)
    if root and root[1]:
        return str(root[1]), True
    return reader.newest_trace_project(trace_id, project_ids), False


def trace_is_in_another_project(
    reader: Any,
    trace_id: str,
    project_id: str,
    project_ids: list[str],
    *,
    rooted: bool,
) -> bool:
    """Whether another of ``project_ids`` holds the trace as ``project_id``
    does (``find_trace_project``), so that its project is ambiguous.

    A trace whose root is in one project and whose other spans are in another,
    as two services of one request store it, belongs to its root's project.
    """
    others = [pid for pid in project_ids if pid != project_id]
    if not others:
        return False
    if not rooted:
        return reader.newest_trace_project(trace_id, others) in others
    root = reader.root_ids_by_trace_ids([trace_id], project_ids=others).get(trace_id)
    return bool(root) and root[1] in others


def resolve_ch_trace_project(
    trace_id: object,
    context: ToolContext,
    *,
    reader: Any | None = None,
    preferred_project_id: str | None = None,
) -> tuple[Project | None, str | None]:
    """Resolve a ClickHouse-only trace's authorized PG ``Project``.

    Collector traces write spans directly to ClickHouse without creating a
    PostgreSQL ``Trace`` row. This resolves the trace strictly within the
    caller's authorized project scope using the span reader's ``project_ids``
    filter, refusing cross-workspace projects as not found and refusing
    ambiguous multi-project trace IDs when no ``preferred_project_id`` pins
    the project.

    Returns ``(project, error_message)``. When ``project`` is ``None`` and
    ``error_message`` is ``None``, the trace does not exist in scope.
    """
    from contextlib import nullcontext

    from tracer.models.project import Project
    from tracer.services.clickhouse.v2 import get_reader

    trace_id_str = str(trace_id)
    scoped_projects = Project.no_workspace_objects.filter(
        project_scope_q(context, project_prefix="")
    )
    scoped_project_ids: list[str] = [
        str(pk) for pk in scoped_projects.values_list("id", flat=True)
    ]
    if not scoped_project_ids:
        return None, None

    reader_cm = nullcontext(reader) if reader is not None else get_reader()
    with reader_cm as ch_reader:
        project_id: str | None = None
        rooted = False
        if preferred_project_id and str(preferred_project_id) in scoped_project_ids:
            project_id, rooted = find_trace_project(
                ch_reader, trace_id_str, [str(preferred_project_id)]
            )
        pinned = project_id is not None
        if not pinned:
            project_id, rooted = find_trace_project(
                ch_reader, trace_id_str, scoped_project_ids
            )
        if not project_id:
            return None, None
        project = scoped_projects.filter(id=project_id).first()
        if project is None:
            return None, None
        if not pinned and trace_is_in_another_project(
            ch_reader,
            trace_id_str,
            str(project.id),
            scoped_project_ids,
            rooted=rooted,
        ):
            return (
                None,
                (
                    f"Trace `{trace_id_str}` exists in more than one project "
                    "in this workspace, so its project cannot be resolved."
                ),
            )
        return project, None
