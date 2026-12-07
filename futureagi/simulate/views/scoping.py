from uuid import UUID

from django.db.models import Q

from tfc.utils.workspace_scope import no_rows_q, workspace_reads_closed


def run_test_workspace_filter(request, relation_prefix=""):
    """Return a Q object limiting a RunTest relation to the active workspace.

    With no workspace, an organization Admin sees the organization and a
    request with no organization is unchanged; anyone else matches nothing.
    """
    workspace = getattr(request, "workspace", None)
    if workspace is None:
        if workspace_reads_closed(request):
            return no_rows_q()
        return Q()

    prefix = f"{relation_prefix}__" if relation_prefix else ""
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
