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

from tfc.utils.base_viewset import reads_every_workspace_of
from tracer.models.why import RESCORE_CONFIG_KEY


def project_workspace_scope_q(
    organization_id,
    workspace,
    *,
    reads_every_workspace: bool = False,
    project_prefix: str = "project__",
) -> Q:
    """Rows whose ``project`` lies in ``workspace``.

    The default workspace also owns the organization's projects that sit in no
    workspace, and those of any other default workspace in the organization.
    With no workspace the selector denies by default unless a trusted caller
    explicitly passes ``reads_every_workspace=True`` for the checked org.
    """
    if not organization_id:
        return Q(pk__in=[])
    if not workspace:
        if reads_every_workspace:
            return Q()
        return Q(pk__in=[])
    if getattr(workspace, "is_default", False):
        return (
            Q(**{f"{project_prefix}workspace": workspace})
            | Q(
                **{
                    f"{project_prefix}workspace__is_default": True,
                    f"{project_prefix}workspace__organization_id": organization_id,
                }
            )
            | Q(
                **{
                    f"{project_prefix}workspace__isnull": True,
                    f"{project_prefix}organization_id": organization_id,
                }
            )
        )
    return Q(**{f"{project_prefix}workspace": workspace})


def public_eval_config_scope(request) -> Q:
    """Saved configs the caller may discover or supply to an ordinary run.

    The organization is resolved as the custom eval config views resolve it:
    the request's organization, else the user's. A request that sends a
    workspace sees the configs of projects in that workspace; one that sends
    none sees every config of its organization only when the caller reads
    every workspace of it (``reads_every_workspace_of``), else none. A re-score's own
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
    reads_all = workspace is None and reads_every_workspace_of(request, org)
    return (
        (Q(config__isnull=True) | ~Q(config__has_key=RESCORE_CONFIG_KEY))
        & Q(project__organization_id=org.pk)
        & project_workspace_scope_q(org.pk, workspace, reads_every_workspace=reads_all)
    )


def eval_tasks_in_scope(
    queryset: QuerySet,
    *,
    organization,
    workspace,
    reads_every_workspace: bool = False,
) -> QuerySet:
    """Narrow ``queryset`` to the tasks ``organization`` may act on in
    ``workspace``: its own, in a live project, in that workspace. No
    workspace narrows to the organization only. A re-score's own task is
    never in scope.

    No organization means nothing. With no workspace the default is deny; a
    trusted caller may pass ``reads_every_workspace=True`` for the one org it
    checked. For a default workspace the filter reaches the project's workspace
    through an outer join, so a caller that locks the result must lock with
    ``select_for_update(of=("self",))`` — PostgreSQL refuses a lock on the
    nullable side of an outer join.
    """
    if organization is None:
        return queryset.none()
    if not workspace and not reads_every_workspace:
        return queryset.none()
    return queryset.filter(
        project__organization_id=organization.id,
        project__deleted=False,
        why_rescores__isnull=True,
    ).filter(
        project_workspace_scope_q(
            organization.id,
            workspace,
            reads_every_workspace=reads_every_workspace,
        )
    )


__all__ = [
    "eval_tasks_in_scope",
    "project_workspace_scope_q",
    "public_eval_config_scope",
]
