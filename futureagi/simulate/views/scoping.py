from uuid import UUID

from django.db.models import Q

from tfc.utils.base_viewset import no_workspace_q


def run_test_workspace_filter(request, relation_prefix=""):
    """Return a Q object limiting a RunTest relation to the active workspace.

    With no workspace, every workspace for an organization Admin or Owner and
    none for anyone else (``no_workspace_q``).
    """
    workspace = getattr(request, "workspace", None)
    if workspace is None:
        return no_workspace_q(request)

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
