"""Which eval tasks, eval configs and projects a caller may act on.

One tenant scope for every surface that resolves an eval task, an eval config
or their project by id — the eval-task and eval-config endpoints and the AI
tools — so a row in another workspace of the same organization, or in a
deleted project, is refused the same way whichever surface asks. ``EvalTask``
carries no workspace of its own, so the manager's automatic workspace filter
never applies to it; the scope has to go through the task's project.
``CustomEvalConfig`` carries neither a workspace nor an organization, so its
scope goes through its project the same way.
"""

from __future__ import annotations

from django.db.models import Q, QuerySet


def project_workspace_scope_q(
    organization_id, workspace, *, project_prefix="project__"
) -> Q:
    """Rows whose project lies in ``workspace``; ``project_prefix`` is the
    lookup path to that project, ``""`` for projects themselves.

    The default workspace also owns the organization's projects that sit in no
    workspace, and those of any other default workspace in the organization. No
    workspace narrows nothing — the organization filter is the caller's.
    """
    if not workspace:
        return Q()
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


def projects_in_scope(queryset: QuerySet, *, organization, workspace) -> QuerySet:
    """Narrow ``queryset`` to the live projects ``organization`` may use in
    ``workspace``: the projects an eval task or an eval config may name.

    No organization means nothing.
    """
    if organization is None:
        return queryset.none()
    return queryset.filter(organization_id=organization.id, deleted=False).filter(
        project_workspace_scope_q(organization.id, workspace, project_prefix="")
    )


def eval_configs_in_scope(
    queryset: QuerySet, *, organization, workspace, project_id=None
) -> QuerySet:
    """Narrow ``queryset`` to the live eval configs ``organization`` may use in
    ``workspace``, of a live project; ``project_id`` narrows them to that
    project's own.

    No organization means nothing.
    """
    if organization is None:
        return queryset.none()
    queryset = queryset.filter(
        deleted=False,
        project__organization_id=organization.id,
        project__deleted=False,
    ).filter(project_workspace_scope_q(organization.id, workspace))
    if project_id:
        queryset = queryset.filter(project_id=project_id)
    return queryset


def eval_tasks_in_scope(queryset: QuerySet, *, organization, workspace) -> QuerySet:
    """Narrow ``queryset`` to the tasks ``organization`` may act on in
    ``workspace``: its own, in a live project, in that workspace.

    No organization means nothing. For a default workspace the filter reaches
    the project's workspace through an outer join, so a caller that locks the
    result must lock with ``select_for_update(of=("self",))`` — PostgreSQL
    refuses a lock on the nullable side of an outer join.
    """
    if organization is None:
        return queryset.none()
    return queryset.filter(
        project__organization_id=organization.id,
        project__deleted=False,
    ).filter(project_workspace_scope_q(organization.id, workspace))


__all__ = [
    "eval_configs_in_scope",
    "eval_tasks_in_scope",
    "project_workspace_scope_q",
    "projects_in_scope",
]
