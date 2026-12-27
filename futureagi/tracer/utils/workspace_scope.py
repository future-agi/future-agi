from typing import Any

from django.db.models import Q, QuerySet

from model_hub.utils.workspace_scope import stored_workspace_filter
from tfc.utils.base_viewset import (
    no_rows_q,
    reads_no_workspace_rows,
    withholds_workspace_rows,
    workspace_read_allowed,
)
from tracer.models.project import Project


def get_request_organization(request):
    return getattr(request, "organization", None) or getattr(
        getattr(request, "user", None), "organization", None
    )


def _project_in_workspace_q(
    organization: Any, workspace: Any, project_prefix: str = "project__"
) -> Q:
    """Resolved-workspace predicate for a Project relation, with no identity resolution."""
    if getattr(workspace, "is_default", False):
        return (
            Q(**{f"{project_prefix}workspace": workspace})
            | Q(
                **{
                    f"{project_prefix}workspace__is_default": True,
                    f"{project_prefix}workspace__organization": organization,
                }
            )
            | Q(**{f"{project_prefix}workspace__isnull": True})
        )
    return Q(**{f"{project_prefix}workspace": workspace})


def project_workspace_scope_q(request, project_prefix="project__"):
    """Rows whose project lies in the request's organization and workspace.

    With no organization the filter matches no rows. With no workspace, an
    authenticated request follows the Admin/Owner-only rule
    (``reads_no_workspace_rows``), matching no rows for non-Admin/Owner callers
    or requests marked to withhold workspace rows (``withholds_workspace_rows``),
    while non-HTTP task scopes without an authenticated user keep org scope.
    """
    organization = get_request_organization(request)
    if organization is None:
        return no_rows_q()
    scope = Q(**{f"{project_prefix}organization": organization})

    workspace = getattr(request, "workspace", None) or getattr(
        getattr(request, "user", None), "workspace", None
    )
    if not workspace:
        if withholds_workspace_rows(request):
            return no_rows_q()
        user = getattr(request, "user", None)
        if getattr(user, "is_authenticated", False) is True and reads_no_workspace_rows(
            request
        ):
            return no_rows_q()
    if workspace:
        scope &= _project_in_workspace_q(organization, workspace, project_prefix)

    return scope


def project_queryset_for_request(request):
    manager = getattr(Project, "no_workspace_objects", Project.objects)
    return manager.filter(
        project_workspace_scope_q(request, project_prefix=""),
        deleted=False,
    )


def project_queryset_for_stored_workspace(workspace) -> QuerySet[Project]:
    """Read projects for a trusted stored job scope after reloading its workspace."""
    return Project.no_workspace_objects.filter(
        stored_workspace_filter(workspace), deleted=False
    )


def deleted_project_ids_for_stored_workspace(workspace, ids) -> set[str]:
    """Ids among *ids* that are soft-deleted projects of this stored workspace."""
    return {
        str(pk)
        for pk in Project.with_simulation.filter(
            stored_workspace_filter(workspace),
            simulation_agent__isnull=True,
            deleted=True,
            id__in=ids,
        ).values_list("id", flat=True)
    }


def request_project_scope_q(
    request: Any, project_prefix: str = "project__", *, organization: Any
) -> Q:
    """Strict explicit-organization scope for a Project relation.

    Checks :func:`workspace_read_allowed` first and never falls back to user-side
    workspace or organization attributes.
    """
    if not workspace_read_allowed(request, organization):
        return Q(**{f"{project_prefix}pk__in": []})
    scope = Q(**{f"{project_prefix}organization": organization})
    workspace = request.workspace
    if workspace is not None:
        scope &= _project_in_workspace_q(organization, workspace, project_prefix)
    return scope


def request_project_queryset(request: Any, *, organization: Any) -> QuerySet[Project]:
    """Live non-deleted Projects visible to ``request`` under explicit ``organization``."""
    manager = getattr(Project, "no_workspace_objects", Project.objects)
    return manager.filter(
        request_project_scope_q(request, project_prefix="", organization=organization),
        deleted=False,
    )


def project_for_member(user, organization_id, project_id, workspace_id=None):
    """Return the project ``user`` may read in ``organization_id``, or None.

    For callers without a request (such as sockets). Starts from the same
    base as ``project_queryset_for_request`` (the organization's projects,
    not deleted) and then applies ``User.can_access_workspace`` to the
    project's workspace. A project without a workspace belongs to the
    organization's active default workspace, as in the request scope; when
    the organization has no active default workspace, only an organization
    Admin or Owner (``User.has_global_workspace_access``) may read it,
    matching HTTP requests that resolve no workspace. Synchronous; call it
    from a database thread.
    """

    from accounts.models.workspace import Workspace

    if (
        user is None
        or not getattr(user, "is_active", False)
        or organization_id is None
        or project_id is None
    ):
        return None
    manager = getattr(Project, "no_workspace_objects", Project.objects)
    project = (
        manager.filter(id=project_id, organization_id=organization_id, deleted=False)
        .select_related("organization", "workspace__organization")
        .first()
    )
    if project is None:
        return None

    workspace = project.workspace
    if workspace is None:
        workspace = (
            Workspace.no_workspace_objects.filter(
                organization_id=project.organization_id,
                is_default=True,
                is_active=True,
                deleted=False,
            )
            .select_related("organization")
            .first()
        )
        if workspace is None:
            if workspace_id is not None:
                return None
            if user.has_global_workspace_access(project.organization):
                return project
            return None

    if (
        workspace.deleted
        or not workspace.is_active
        or workspace.organization_id != project.organization_id
    ):
        return None
    if workspace_id is not None and str(workspace.id) != str(workspace_id):
        return None
    return project if user.can_access_workspace(workspace) else None
