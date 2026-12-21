from uuid import UUID

from django.db.models import Q
from rest_framework.exceptions import PermissionDenied

from tfc.utils.base_model import workspace_scope_q
from tfc.utils.base_viewset import no_workspace_q


def request_read_scope(request, model=None):
    """The caller's organization and the workspace filter a read goes through.

    Both come from the request as authentication resolved them: the request's
    organization, and its workspace (or the ``X-Workspace-Id`` the caller may
    use). The organization or workspace stored on the account never stands in
    for them. A workspace of another organization reads nothing, and so does
    an ``X-Workspace-Id`` the caller may not use.

    With ``model``, the filter is the shared default-workspace rule
    (``workspace_scope_q``): a default workspace also reads the organization's
    other default workspaces and its rows with no workspace. Without it, the
    filter is exactly the request's workspace.

    A request with no workspace follows the shared rule for one: an
    organization Admin or Owner reads every workspace of the organization, and
    anyone else reads nothing.

    Returns ``(organization, filter)``, or ``None`` when the request reads
    nothing.
    """
    from simulate.services.harness_provider import request_workspace

    organization = getattr(request, "organization", None)
    if organization is None:
        return None
    try:
        workspace = request_workspace(request)
    except PermissionDenied:
        return None
    if workspace is None:
        user = getattr(request, "user", None)
        reads_every_workspace = getattr(user, "has_global_workspace_access", None)
        if reads_every_workspace is None or not reads_every_workspace(organization):
            return None
        return organization, Q()
    if workspace.organization_id != organization.id:
        return None
    if model is not None:
        return organization, workspace_scope_q(model, workspace)
    return organization, Q(workspace=workspace)


def run_test_workspace_filter(request, relation_prefix=""):
    """Return a Q object limiting a RunTest relation to the active workspace.

    With no workspace, every workspace of the request's explicit organization
    for an organization Admin or Owner and none for anyone else
    (``no_workspace_q``).
    """
    prefix = f"{relation_prefix}__" if relation_prefix else ""
    workspace = getattr(request, "workspace", None)
    if workspace is None:
        return no_workspace_q(
            request,
            organization=getattr(request, "organization", None),
            organization_lookup=f"{prefix}organization",
        )

    workspace_query = Q(**{f"{prefix}workspace": workspace})
    if getattr(workspace, "is_default", False):
        workspace_query |= Q(
            **{
                f"{prefix}workspace__is_default": True,
                f"{prefix}workspace__organization_id": workspace.organization_id,
            }
        ) | Q(**{f"{prefix}workspace__isnull": True})

    return workspace_query


def scoped_harness_environment(request, environment_id):
    """Resolve one authored environment within the caller's organization and workspace."""
    from simulate.models import HostedHarnessJob
    from simulate.services.harness_provider import request_organization, scope_jobs

    try:
        identifier = UUID(str(environment_id))
    except ValueError:
        return None
    return (
        scope_jobs(
            HostedHarnessJob.no_workspace_objects.filter(
                organization=request_organization(request),
                environment__isnull=True,
                deleted=False,
            ),
            request,
        )
        .filter(id=identifier)
        .first()
    )
