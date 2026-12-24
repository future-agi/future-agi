"""Shared prompt version and label resolution for single-span and batch trace ingest.

Resolution rules:
1. When ``prompt_template_version`` is present, resolve by ``(organization,
   workspace, name, version)`` whether or not a label was sent, without requiring
   the label to still point at that version. If a label name was also sent,
   resolve the observed ``PromptLabel`` separately and record it only when a
   live label exists.
2. When ``prompt_template_version`` is absent and ``prompt_template_label`` is present,
   resolve the version that currently holds that live label within the project's
   workspace scope.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from django.db.models import Case, IntegerField, Q, Value, When

from model_hub.models.prompt_label import PromptLabel
from model_hub.models.run_prompt import PromptVersion
from model_hub.utils.workspace_scope import workspace_filter

if TYPE_CHECKING:
    from accounts.models import Workspace


def prompt_template_scope(workspace: Workspace | None, organization_id: Any) -> Q:
    """Templates a workspace sees, matching the Prompts managers' rule.

    A non-default workspace sees only its own templates; a default workspace,
    or no workspace, sees the organization's default-workspace templates and
    those without a workspace.
    """
    if workspace is not None:
        return cast(
            Q,
            workspace_filter(workspace, field_name="original_template__workspace"),
        )
    return Q(original_template__workspace__isnull=True) | Q(
        original_template__workspace__is_default=True,
        original_template__workspace__organization_id=organization_id,
    )


def prompt_lookup_key(
    organization_id: Any,
    prompt_details: dict[str, Any] | None,
    workspace_id: Any = None,
) -> tuple[str, str, str, str, str] | None:
    """Return a canonical cache key for prompt linking, or None if unlinkable."""
    if not prompt_details:
        return None
    name = prompt_details.get("prompt_template_name") or ""
    version = prompt_details.get("prompt_template_version") or ""
    label = prompt_details.get("prompt_template_label") or ""
    if not name or (not version and not label):
        return None
    return (
        str(organization_id),
        str(workspace_id or ""),
        str(name),
        str(version),
        str(label),
    )


def _resolve_observed_label(
    organization_id: Any,
    prompt_version: PromptVersion,
    label_name: str,
) -> PromptLabel | None:
    """Find a live PromptLabel by name without requiring it to still be on the version."""
    attached_ids = list(
        prompt_version.labels.through.objects.filter(
            promptversion_id=prompt_version.id
        ).values_list("promptlabel_id", flat=True)
    )
    if attached_ids:
        attached = PromptLabel.no_workspace_objects.filter(
            id__in=attached_ids,
            name=label_name,
            deleted=False,
        ).first()
        if attached is not None:
            return attached

    template_workspace_id = getattr(
        getattr(prompt_version, "original_template", None), "workspace_id", None
    )
    scope = Q(organization_id=organization_id) | Q(organization__isnull=True)
    if template_workspace_id is not None:
        scope &= Q(workspace_id=template_workspace_id) | Q(workspace__isnull=True)
    else:
        scope &= Q(workspace__isnull=True)

    return (
        PromptLabel.no_workspace_objects.filter(
            scope,
            name=label_name,
            deleted=False,
        )
        .annotate(
            _priority=Case(
                When(organization_id=organization_id, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("_priority", "created_at")
        .first()
    )


def resolve_prompt_version_and_label(
    organization_id: Any,
    *,
    prompt_template_name: str | None,
    prompt_template_version: str | None = None,
    prompt_template_label: str | None = None,
    workspace: Workspace | None = None,
) -> tuple[PromptVersion | None, PromptLabel | None]:
    """Resolve ``(PromptVersion, PromptLabel)`` for an LLM span's prompt details."""
    if not prompt_template_name:
        return None, None

    scope = Q(original_template__organization=organization_id) & prompt_template_scope(
        workspace, organization_id
    )
    ordering: list[Any] = ["-created_at"]
    if workspace is not None:
        own_first = Case(
            When(original_template__workspace_id=workspace.id, then=Value(0)),
            default=Value(1),
            output_field=IntegerField(),
        )
        ordering = [own_first, "-created_at"]

    if prompt_template_version:
        prompt_version = (
            PromptVersion.objects.select_related("original_template")
            .filter(
                scope,
                original_template__name=prompt_template_name,
                template_version=prompt_template_version,
                deleted=False,
                original_template__deleted=False,
            )
            .order_by(*ordering)
            .first()
        )
        if prompt_version is None:
            return None, None
        req_label = (
            _resolve_observed_label(
                organization_id, prompt_version, prompt_template_label
            )
            if prompt_template_label
            else None
        )
        return prompt_version, req_label

    if not prompt_template_label:
        return None, None

    prompt_version = (
        PromptVersion.objects.filter(
            scope,
            original_template__name=prompt_template_name,
            labels__name=prompt_template_label,
            # Same filter() call as the name, so one live label row must match both.
            labels__deleted=False,
            # A soft-deleted version or template never resolves.
            deleted=False,
            original_template__deleted=False,
        )
        .order_by(*ordering)
        .first()
    )
    if prompt_version is None:
        return None, None

    prompt_labels_ids = prompt_version.labels.through.objects.filter(
        promptversion_id=prompt_version.id
    ).values_list("promptlabel_id", flat=True)
    req_label = (
        PromptLabel.no_workspace_objects.filter(
            id__in=prompt_labels_ids,
            name=prompt_template_label,
            deleted=False,
        ).first()
        if prompt_labels_ids
        else None
    )
    if req_label is None:
        return None, None
    return prompt_version, req_label
