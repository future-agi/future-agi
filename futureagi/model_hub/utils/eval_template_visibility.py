"""Which eval templates a caller may read in full (criteria and config)."""

from collections.abc import Iterable
from typing import Any

from django.db.models import Q

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate


def eval_template_workspace_q(workspace: Any) -> Q:
    """Templates of ``workspace`` in its organization.

    Organization-level rows (no workspace) are shared by every workspace of
    that organization.
    """
    return Q(organization_id=workspace.organization_id) & (
        Q(workspace=workspace) | Q(workspace__isnull=True)
    )


def builtin_eval_template_q() -> Q:
    """Built-in templates: system owner, no organization and no workspace."""
    return Q(
        owner=OwnerChoices.SYSTEM.value,
        organization__isnull=True,
        workspace__isnull=True,
    )


def visible_eval_template_q(organization_id: Any, workspace: Any) -> Q:
    """Filter for the templates the caller may read in full.

    Built-in templates are readable by everyone. Any other template must be in
    the caller's workspace or be an organization-level row of the caller's
    organization (see ``eval_template_workspace_q``). With no
    organization, no workspace, or a workspace of another organization, only
    built-in templates are readable. Add ``deleted=False`` when the manager
    does not already exclude deleted rows.
    """
    visible = builtin_eval_template_q()
    if (
        organization_id
        and workspace is not None
        and str(workspace.organization_id) == str(organization_id)
    ):
        visible |= eval_template_workspace_q(workspace)
    return visible


def request_visible_eval_template_q(request: Any) -> Q:
    """``visible_eval_template_q`` for the organization and workspace of
    ``request`` (the workspace context when the request has none)."""
    from tfc.middleware.workspace_context import get_current_workspace

    organization = getattr(request, "organization", None) or getattr(
        getattr(request, "user", None), "organization", None
    )
    workspace = getattr(request, "workspace", None) or get_current_workspace()
    return visible_eval_template_q(getattr(organization, "id", None), workspace)


def visible_eval_template_ids(
    template_ids: Iterable[Any],
    organization_id: Any,
    workspace: Any,
) -> set[str]:
    """Return the ids (as strings) of the templates the caller may read in full.

    Same rule as ``visible_eval_template_q``. Deleted templates are never
    readable.
    """
    ids = {str(template_id) for template_id in template_ids if template_id}
    if not ids:
        return set()
    return {
        str(template_id)
        for template_id in EvalTemplate.no_workspace_objects.filter(
            visible_eval_template_q(organization_id, workspace),
            id__in=ids,
            deleted=False,
        ).values_list("id", flat=True)
    }
