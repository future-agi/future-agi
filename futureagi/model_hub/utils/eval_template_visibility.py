"""Which eval templates a caller may read in full (criteria and config)."""

from collections.abc import Iterable
from typing import Any

from django.db.models import Q

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate


def eval_template_workspace_q(workspace: Any) -> Q:
    """Templates in ``workspace`` (plus legacy org-level rows on the default workspace)."""
    in_workspace = Q(organization_id=workspace.organization_id, workspace=workspace)
    if getattr(workspace, "is_default", False):
        in_workspace |= Q(
            organization_id=workspace.organization_id,
            workspace__isnull=True,
        )
    return in_workspace


def visible_eval_template_q(
    organization_id: Any,
    workspace: Any,
    *,
    has_global_workspace_access: bool = False,
) -> Q:
    """Templates a caller may read: built-ins plus templates in their active scope."""
    builtin = Q(
        owner=OwnerChoices.SYSTEM.value,
        organization__isnull=True,
        workspace__isnull=True,
    )
    if organization_id is None:
        return builtin
    if workspace is not None:
        if str(workspace.organization_id) != str(organization_id):
            return builtin
        return builtin | eval_template_workspace_q(workspace)
    if has_global_workspace_access:
        return builtin | Q(organization_id=organization_id)
    return builtin


def visible_eval_template_ids(
    template_ids: Iterable[Any],
    organization_id: Any,
    workspace: Any,
    *,
    has_global_workspace_access: bool = False,
    include_deleted: bool = False,
    include_legacy_org_level: bool = False,
    include_unassigned: bool = False,
) -> set[str]:
    """Subset of ``template_ids`` (as strings) that the caller may read.

    ``include_deleted`` also counts soft-deleted templates in the caller's
    scope. ``include_legacy_org_level`` also counts the organization's legacy
    rows with no workspace when a global-access caller is on a non-default
    workspace of that organization. ``include_unassigned`` counts those rows for
    every caller, as the eval picker does; it is for evaluations attached to a
    dataset or experiment the caller can open. All stay off for every other
    surface.
    """
    ids = [tid for tid in template_ids if tid]
    if not ids:
        return set()
    if include_deleted:
        templates = EvalTemplate._base_manager.filter(id__in=ids)
    else:
        templates = EvalTemplate.no_workspace_objects.filter(id__in=ids, deleted=False)
    visible_q = visible_eval_template_q(
        organization_id,
        workspace,
        has_global_workspace_access=has_global_workspace_access,
    )
    if (
        (
            include_unassigned
            or (include_legacy_org_level and has_global_workspace_access)
        )
        and organization_id is not None
        and workspace is not None
        and str(workspace.organization_id) == str(organization_id)
    ):
        visible_q |= Q(organization_id=organization_id, workspace__isnull=True)
    return {
        str(tid) for tid in templates.filter(visible_q).values_list("id", flat=True)
    }
