from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from model_hub.models.prompt_label import LabelTypeChoices, PromptLabel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.utils.workspace_scope import workspace_filter
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_workspace,
)


def assign_labels_to_version(template_version_id, label_ids, user, workspace):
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

    return
