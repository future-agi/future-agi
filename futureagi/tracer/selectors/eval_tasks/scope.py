"""Which eval tasks a caller may act on.

One tenant scope for every surface that resolves an eval task by id — the
eval-task endpoints and the AI tools — so a task in another workspace of the
same organization, or in a deleted project, is refused the same way whichever
surface asks. ``EvalTask`` carries no workspace of its own, so the manager's
automatic workspace filter never applies to it; the scope has to go through
the task's project.
"""

from __future__ import annotations

from django.db.models import Q, QuerySet

from tfc.utils.base_viewset import no_rows_q, withholds_workspace_rows
from tracer.models.why import RESCORE_CONFIG_KEY


def project_workspace_scope_q(organization_id, workspace) -> Q:
    """Rows whose ``project`` lies in ``workspace``.

    The default workspace also owns the organization's projects that sit in no
    workspace, and those of any other default workspace in the organization. No
    workspace narrows nothing — the organization filter is the caller's —
    except inside a request that reads no workspace rows
    (``withholds_workspace_rows``), which matches no row.
    """
    if not workspace:
        if withholds_workspace_rows():
            return no_rows_q()
        return Q()
    if getattr(workspace, "is_default", False):
        return (
            Q(project__workspace=workspace)
            | Q(
                project__workspace__is_default=True,
                project__workspace__organization_id=organization_id,
            )
            | Q(
                project__workspace__isnull=True,
                project__organization_id=organization_id,
            )
        )
    return Q(project__workspace=workspace)


def public_eval_config_scope(request) -> Q:
    """Saved configs the caller may discover or supply to an ordinary run.

    The organization is resolved as the custom eval config views resolve it:
    the request's organization, else the user's. A request that sends a
    workspace sees the configs of projects in that workspace; one that sends
    none sees every config of its organization, unless it reads no workspace
    rows (``project_workspace_scope_q``), when it sees none. A re-score's own
    copies (a config holding the re-score key) are never in scope. A request
    whose organization cannot be resolved sees nothing.
    """
    # Imported here: the views that use this scope are imported by
    # tracer.views, so a load-time import of a views module could cycle.
    from tracer.views.observation_span import _get_request_organization

    authenticated = getattr(getattr(request, "user", None), "is_authenticated", False)
    if getattr(request, "organization", None) is None and not authenticated:
        # The helper reads request.user.organization, which an anonymous
        # user (such as the schema generator's fake request) does not have.
        return Q(pk__in=[])
    org = _get_request_organization(request)
    if org is None:
        return Q(pk__in=[])
    workspace = getattr(request, "workspace", None)
    return (
        (Q(config__isnull=True) | ~Q(config__has_key=RESCORE_CONFIG_KEY))
        & Q(project__organization_id=org.pk)
        & project_workspace_scope_q(org.pk, workspace)
    )


def eval_tasks_in_scope(queryset: QuerySet, *, organization, workspace) -> QuerySet:
    """Narrow ``queryset`` to the tasks ``organization`` may act on in
    ``workspace``: its own, in a live project, in that workspace. No
    workspace narrows to the organization only. A re-score's own task is
    never in scope.

    No organization means nothing. For a default workspace the filter reaches
    the project's workspace through an outer join, so a caller that locks the
    result must lock with ``select_for_update(of=("self",))`` — PostgreSQL
    refuses a lock on the nullable side of an outer join.
    """
    if organization is None:
        return queryset.none()
    return queryset.filter(
        project_workspace_scope_q(organization.id, workspace),
        project__organization_id=organization.id,
        project__deleted=False,
        why_rescores__isnull=True,
    )


__all__ = [
    "eval_tasks_in_scope",
    "project_workspace_scope_q",
    "public_eval_config_scope",
]
