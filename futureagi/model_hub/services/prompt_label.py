from collections import defaultdict

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from model_hub.models.prompt_label import (
    LabelTypeChoices,
    PromptLabel,
    PromptLabelEvent,
    PromptLabelEventAction,
    PromptLabelEventActorKind,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.utils.workspace_scope import workspace_filter
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_workspace,
)


def assign_labels_to_version(
    template_version_id,
    label_ids,
    user,
    workspace,
    *,
    actor_kind=PromptLabelEventActorKind.USER,
):
    _org = get_current_organization() or user.organization
    scope_workspace = workspace if workspace is not None else get_current_workspace()

    with transaction.atomic():
        # Resolve the version through a parent template visible in the caller's
        # workspace before any label association is changed.
        visible_templates = PromptTemplate.no_workspace_objects.filter(
            workspace_filter(scope_workspace),
            organization=_org,
            deleted=False,
        )
        template_id = (
            PromptVersion.objects.filter(
                id=template_version_id,
                original_template__in=visible_templates,
                deleted=False,
            )
            .values_list("original_template_id", flat=True)
            .first()
        )
        # Lock the parent template row before the version row. Assignments to
        # sibling versions of one template then run one at a time, so a label
        # moved by one call is never left on a second version by another.
        # ``of=("self",)`` keeps the lock on the template row only; the
        # workspace visibility filter may add an outer join.
        locked_template = (
            visible_templates.select_for_update(of=("self",))
            .filter(pk=template_id)
            .only("id")
            .first()
            if template_id is not None
            else None
        )
        try:
            if locked_template is None:
                raise PromptVersion.DoesNotExist
            template_version = PromptVersion.objects.select_for_update().get(
                id=template_version_id,
                original_template_id=locked_template.id,
                deleted=False,
            )
        except PromptVersion.DoesNotExist:
            raise Exception("Template version does not exist") from None

        labels = PromptLabel.no_workspace_objects.filter(
            Q(organization=_org, workspace=workspace)
            | Q(organization__isnull=True, type=LabelTypeChoices.SYSTEM.value),
            id__in=label_ids,
            deleted=False,
        )

        if len(labels) != len(label_ids):
            valid_label_ids = set(labels.values_list("id", flat=True))
            provided_label_ids = set(label_ids)
            missing_ids = provided_label_ids - valid_label_ids
            raise Exception(
                f"Some labels not found or are not allowed to be assigned: {list(missing_ids)}"
            )

        scope = {
            "template_id": template_version.original_template_id,
            "label_ids": label_ids,
            "version_id": template_version.id,
        }
        before = label_assignments(**scope)

        template_version.labels.through.objects.filter(
            promptversion_id=template_version.id
        ).delete()

        template_version.labels.through.objects.filter(
            promptlabel_id__in=label_ids,
            promptversion__original_template=template_version.original_template,
            promptversion__deleted=False,
        ).exclude(promptversion_id=template_version.id).delete()

        template_version.labels.add(*labels)
        template_version.updated_at = timezone.now()
        template_version.save(update_fields=["updated_at"])
        after = label_assignments(**scope)
        record_label_changes(before, after, user, actor_kind)

    return


def label_event_actor_kind(request):
    """How a label change was signed in. A system API key signs in as the
    organization's earliest user, who did not make the change."""
    api_key = getattr(request, "org_api_key", None)
    if getattr(api_key, "type", None) == "system":
        return PromptLabelEventActorKind.SYSTEM_KEY
    return PromptLabelEventActorKind.USER


def label_assignments(template_id, label_ids=(), version_id=None):
    """(version id, label id) pairs for ``label_ids`` or on ``version_id``, read
    from the through table so global system labels are included."""
    scope = Q(promptlabel_id__in=list(label_ids))
    if version_id is not None:
        scope |= Q(promptversion_id=version_id)
    return set(
        PromptVersion.labels.through.objects.filter(
            scope, promptversion__original_template_id=template_id
        ).values_list("promptversion_id", "promptlabel_id")
    )


def record_label_changes(
    before, after, actor, actor_kind=PromptLabelEventActorKind.USER
):
    """One event per change between two ``label_assignments`` snapshots: a move
    when a label leaves one version for another, else an add or a remove.

    Callers take the template row lock first, so the two snapshots differ only
    by the caller's own writes. Only a ``USER`` change names ``actor``."""
    removed, added = defaultdict(list), defaultdict(list)
    for version_id, label_id in sorted(before - after, key=str):
        removed[label_id].append(version_id)
    for version_id, label_id in sorted(after - before, key=str):
        added[label_id].append(version_id)

    act, rows = PromptLabelEventAction, []
    for label_id in sorted(removed.keys() | added.keys(), key=str):
        sources = removed[label_id]
        for version_id in added[label_id]:
            moved_from = sources.pop(0) if sources else None
            action = act.MOVE if moved_from else act.ADD
            rows.append((version_id, label_id, action, moved_from))
        rows += [(version_id, label_id, act.REMOVE, None) for version_id in sources]

    named = actor_kind == PromptLabelEventActorKind.USER
    actor = actor if named and getattr(actor, "is_authenticated", False) else None
    at = timezone.now()
    return PromptLabelEvent.objects.bulk_create(
        PromptLabelEvent(
            version_id=version_id,
            label_id=label_id,
            action=action,
            at=at,
            actor=actor,
            actor_kind=actor_kind,
            moved_from_id=moved_from,
        )
        for version_id, label_id, action, moved_from in rows
    )
