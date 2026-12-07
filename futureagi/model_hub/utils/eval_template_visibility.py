"""Which eval templates a caller may read in full (criteria and config)."""

from collections.abc import Iterable
from typing import Any

from django.db.models import Q

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate


def eval_template_workspace_q(workspace: Any) -> Q:
    """Templates of ``workspace`` in its organization.

    Older organization-level rows (no workspace) belong to the default
    workspace.
    """
    in_workspace = Q(organization_id=workspace.organization_id, workspace=workspace)
    if getattr(workspace, "is_default", False):
        in_workspace |= Q(
            organization_id=workspace.organization_id,
            workspace__isnull=True,
        )
    return in_workspace


def builtin_eval_template_q() -> Q:
    """Built-in templates: system owner and no organization."""
    return Q(owner=OwnerChoices.SYSTEM.value, organization__isnull=True)


def visible_eval_template_ids(
    template_ids: Iterable[Any],
    organization_id: Any,
    workspace: Any,
) -> set[str]:
    """Return the ids (as strings) of the templates the caller may read in full.

    Built-in templates are readable by everyone. Any other template must be in
    the caller's workspace (see ``eval_template_workspace_q``). With no
    organization, no workspace, or a workspace of another organization, only
    built-in templates are readable. Deleted templates are never readable.
    """
    ids = {str(template_id) for template_id in template_ids if template_id}
    if not ids:
        return set()
    visible = builtin_eval_template_q()
    if (
        organization_id
        and workspace is not None
        and str(workspace.organization_id) == str(organization_id)
    ):
        visible |= eval_template_workspace_q(workspace)
    return {
        str(template_id)
        for template_id in EvalTemplate.no_workspace_objects.filter(
            visible, id__in=ids, deleted=False
        ).values_list("id", flat=True)
    }
