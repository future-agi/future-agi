"""What a stored group of agent evals is judged with, and the corrections it may see."""

from __future__ import annotations

import uuid
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from accounts.models.organization import Organization
from model_hub.models.evals_metric import EvalTemplate


class AgentEngineGroup(models.Model):
    """One eval task or dataset evaluation, and the kind of grading it keeps.

    The profile is stored, not the engine: only the profile can change a verdict.
    """

    class Kind(models.TextChoices):
        EVAL_TASK = "eval_task", "Evaluation task"
        EVAL_COLUMN = "eval_column", "Evaluation column"

    class Profile(models.TextChoices):
        LEGACY = "legacy", "Legacy"
        V2 = "v2", "V2"
        V2_LOOK = "v2+look", "V2 with second look"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    # An EvalTask or a UserEvalMetric.
    object_id = models.UUIDField()
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agent_engine_groups",
    )
    profile = models.CharField(max_length=20, choices=Profile.choices)
    created_at = models.DateTimeField(auto_now_add=True)
    moved_at = models.DateTimeField(null=True, blank=True)
    moved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="moved_agent_engine_groups",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("kind", "object_id"),
                name="agent_engine_group_kind_object_unique",
            )
        ]


def _is_entry(entry: Any) -> bool:
    """Exactly two ids. Nothing a customer wrote may be copied into a set."""
    if not isinstance(entry, dict) or set(entry) != {"feedback_id", "revision"}:
        return False
    try:
        return all(str(uuid.UUID(value)) == value for value in entry.values())
    except (AttributeError, TypeError, ValueError):
        return False


class EvalCalibrationSetQuerySet(models.QuerySet):
    """Bulk writes keep a published set as it is, like ``save`` and ``delete``.

    Django's own cascades do not come through here: deleting an organization or a
    template still deletes its sets.
    """

    def _refuse_published(self) -> None:
        if self.filter(published_at__isnull=False).exists():
            raise ValidationError(EvalCalibrationSet.PUBLISHED)

    def update(self, **kwargs):
        # bulk_update() writes through here too.
        self._refuse_published()
        return super().update(**kwargs)

    update.alters_data = True  # type: ignore[attr-defined]

    def delete(self):
        self._refuse_published()
        return super().delete()

    delete.alters_data = True  # type: ignore[attr-defined]
    delete.queryset_only = True  # type: ignore[attr-defined]

    def bulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=False,
        update_fields=None,
        unique_fields=None,
    ):
        """Only adds sets, and only what ``save`` would take: an upsert could write
        over a published one."""
        if update_conflicts:
            raise ValidationError(EvalCalibrationSet.PUBLISHED)
        objs = list(objs)
        for one in objs:
            one.clean()
        return super().bulk_create(
            objs,
            batch_size,
            ignore_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )

    bulk_create.alters_data = True  # type: ignore[attr-defined]


class EvalCalibrationSet(models.Model):
    """The corrections of one organization that v2 agent judges may see as examples.

    It names corrections and the revision of their vectors, never their text, so a
    correction that is deleted or edited afterwards drops out of every later run.
    Stored results name the set, so a published one never changes.
    """

    PUBLISHED = "A published calibration set cannot be changed."

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    eval_template = models.ForeignKey(
        EvalTemplate,
        on_delete=models.CASCADE,
        related_name="calibration_sets",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="eval_calibration_sets",
    )
    version = models.PositiveIntegerField()
    # [{"feedback_id": ..., "revision": ...}]. An empty set is a valid one.
    entries = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_eval_calibration_sets",
    )
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = EvalCalibrationSetQuerySet.as_manager()

    class Meta:
        constraints = [
            # Also the index that finds the newest set of a template.
            models.UniqueConstraint(
                fields=("eval_template", "organization", "version"),
                name="eval_calibration_template_org_version_unique",
            )
        ]

    @property
    def revisions(self) -> dict[str, str]:
        return {entry["feedback_id"]: entry["revision"] for entry in self.entries}

    def clean(self):
        super().clean()
        if not isinstance(self.entries, list) or not all(map(_is_entry, self.entries)):
            raise ValidationError(
                {"entries": "Each entry is a feedback_id and a revision, both UUIDs."}
            )
        if len(self.revisions) != len(self.entries):
            raise ValidationError({"entries": "A correction may be named once."})

    def _refuse_published(self) -> None:
        if type(self).objects.filter(pk=self.pk, published_at__isnull=False).exists():
            raise ValidationError(self.PUBLISHED)

    def save(self, *args, **kwargs):
        self._refuse_published()
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        self._refuse_published()
        return super().delete(*args, **kwargs)
