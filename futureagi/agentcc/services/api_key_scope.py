"""Shared workspace scoping for gateway API key querysets."""

from collections.abc import Callable
from typing import Any

from django.db.models import Q, QuerySet

from accounts.models.workspace import Workspace
from agentcc.models import AgentccAPIKey
from tfc.utils.base_viewset import reads_every_workspace, withholds_workspace_rows


def workspace_of(api_key: AgentccAPIKey) -> Workspace | None:
    """The workspace ``api_key`` belongs to: its own, or else its project's.

    None for an organization-wide key.
    """
    if api_key.workspace_id is not None:
        return api_key.workspace
    project = api_key.project
    return project.workspace if project is not None else None


def scope_api_keys_for_request(
    qs: QuerySet[AgentccAPIKey],
    request: Any,
    *,
    no_workspace_read_allowed: Callable[[Any], bool] = reads_every_workspace,
) -> QuerySet[AgentccAPIKey]:
    """Filter an org-scoped AgentccAPIKey queryset to the caller's workspace.

    A key with no workspace and no workspace-scoped project is organization-wide
    and readable from any workspace in the organization. A key tagged with a
    workspace, or linked to a workspace-scoped project, is readable only from
    that workspace (including the default-workspace sibling rule). When that
    workspace was deleted, a key that is still active goes on working, so who
    may revoke it reads it from any workspace: an organization Admin or Owner,
    and the person the key belongs to. A request marked with no workspace access
    reads none; a request without a workspace reads the organization's keys only
    when ``no_workspace_read_allowed`` holds (organization Admins and Owners).
    """
    if withholds_workspace_rows(request):
        return qs.none()

    workspace = getattr(request, "workspace", None)
    if workspace is not None:
        may_revoke = Q(status=AgentccAPIKey.ACTIVE)
        if not reads_every_workspace(request):
            # A key without a person is nobody's own.
            user = getattr(request, "user", None)
            may_revoke &= Q(user__isnull=False, user_id=getattr(user, "pk", None))
        workspace_scope = (
            Q(workspace__isnull=True)
            | Q(workspace_id=workspace.id)
            | (Q(workspace__is_active=False) & may_revoke)
        )
        project_scope = (
            Q(project__isnull=True)
            | Q(project__workspace__isnull=True)
            | Q(project__workspace_id=workspace.id)
            | (Q(project__workspace__is_active=False) & may_revoke)
        )
        if getattr(workspace, "is_default", False):
            workspace_scope |= Q(
                workspace__is_default=True,
                workspace__organization_id=workspace.organization_id,
            )
            project_scope |= Q(
                project__workspace__is_default=True,
                project__workspace__organization_id=workspace.organization_id,
            )
        return qs.filter(workspace_scope, project_scope)

    if not no_workspace_read_allowed(request):
        return qs.none()

    return qs
