import uuid

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace

# Re-export from the single canonical definition in annotation_queues.
# Kept as an alias so existing imports (e.g. ``from model_hub.models.score
# import SCORE_SOURCE_FK_MAP``) continue to work.
from model_hub.models.annotation_queues import (  # noqa: E402, F401
    SOURCE_TYPE_FK_MAP as SCORE_SOURCE_FK_MAP,
)
from model_hub.models.choices import QueueItemSourceType, ScoreSource
from model_hub.models.develop_annotations import AnnotationsLabels
from tfc.utils.base_model import BaseModel
from tracer.services.derived_metrics.pg_response_hooks import (
    PgResponseAllManager,
    PgResponseBaseManager,
    PgResponseNoWorkspaceManager,
    pg_response_save,
)


class Score(BaseModel):
    """
    Universal annotation/score primitive.

    Attaches to exactly ONE source object via source_type discriminator + FK.
    Whether created from an annotation queue, inline annotation on a trace,
    or programmatically via API — it's the same Score object, visible everywhere.

    """

    # Subclasses of BaseModel's managers; the django-stubs plugin declares the
    # base managers as ClassVars, so these same-name overrides need an ignore.
    objects = PgResponseBaseManager()  # type: ignore[misc]
    all_objects = PgResponseAllManager()  # type: ignore[misc]
    no_workspace_objects = PgResponseNoWorkspaceManager()  # type: ignore[misc]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # ── Source reference (exactly one FK populated) ──────────────────────
    source_type = models.CharField(
        max_length=30,
        choices=QueueItemSourceType.get_choices(),
    )
    # CH scale migration (SCALE_ARCHITECTURE.md §5/§9a): Trace, ObservationSpan
    # and TraceSession move to ClickHouse, so their DB FK constraints are
    # dropped here via db_constraint=False — this is the reversible EXPAND step.
    # The column + ORM accessor are kept (no code breaks; joins still resolve
    # while the PG tables exist), but the constraint no longer pins the PG
    # table or rejects a CH-resident / TTL'd reference. CONTRACT (later) swaps
    # these to plain id fields once reads are migrated off the joins.
    trace = models.ForeignKey(
        "tracer.Trace",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scores",
        db_constraint=False,
    )
    observation_span = models.ForeignKey(
        "tracer.ObservationSpan",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scores",
        db_constraint=False,
    )
    trace_session = models.ForeignKey(
        "tracer.TraceSession",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scores",
        db_constraint=False,
    )
    call_execution = models.ForeignKey(
        "simulate.CallExecution",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scores",
    )
    prototype_run = models.ForeignKey(
        "model_hub.RunPrompter",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scores",
    )
    dataset_row = models.ForeignKey(
        "model_hub.Row",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scores",
    )

    # ── What was scored ──────────────────────────────────────────────────
    label = models.ForeignKey(
        AnnotationsLabels,
        on_delete=models.CASCADE,
        related_name="scores",
    )
    value = models.JSONField()
    value_history = models.JSONField(default=list, blank=True)
    value_updated_at = models.DateTimeField(
        null=True, default=timezone.now, editable=False
    )

    # ── Who scored it ────────────────────────────────────────────────────
    annotator = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scores",
    )
    score_source = models.CharField(
        max_length=20,
        choices=ScoreSource.get_choices(),
        default=ScoreSource.HUMAN.value,
    )
    notes = models.TextField(null=True, blank=True)

    # ── Queue provenance (optional) ─────────────────────────────────────
    queue_item = models.ForeignKey(
        "model_hub.QueueItem",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scores",
    )

    # ── Scoping ──────────────────────────────────────────────────────────
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="scores",
    )
    project = models.ForeignKey(
        "model_hub.DevelopAI",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="scores",
    )
    tracer_project_id = models.UUIDField(null=True, blank=True)
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="scores",
    )

    class Meta:
        indexes = [
            models.Index(fields=["trace", "label"]),
            models.Index(fields=["observation_span", "label"]),
            models.Index(fields=["trace_session", "label"]),
            models.Index(fields=["call_execution", "label"]),
            models.Index(fields=["source_type", "label", "created_at"]),
            models.Index(fields=["dataset_row", "label"]),
            models.Index(fields=["prototype_run", "label"]),
            models.Index(fields=["queue_item"]),
            models.Index(
                fields=["tracer_project_id", "label"],
                name="idx_score_tracer_project_label",
            ),
            # The public scores listing: one project's live scores in a
            # creation-time window, paged by (created_at, id).
            models.Index(
                fields=["tracer_project_id", "created_at", "id"],
                name="score_proj_created_live_idx",
                condition=Q(deleted=False),
            ),
            # The same listing by update time (window_on=updated_at): one
            # project's scores, deleted ones included, paged by (updated_at, id).
            # A score with no project is never listed, so it stays out.
            models.Index(
                fields=["tracer_project_id", "updated_at", "id"],
                name="score_proj_updated_idx",
                condition=Q(tracer_project_id__isnull=False),
            ),
        ]
        constraints = [
            # One score per (source, label, annotator, queue_item). Including
            # queue_item lets the same annotator score the same label on the
            # same source independently per queue — required because a trace
            # can belong to multiple annotation queues with overlapping labels
            # and each queue is its own review context.
            models.UniqueConstraint(
                fields=["trace", "label", "annotator", "queue_item"],
                condition=Q(deleted=False, trace__isnull=False),
                name="unique_score_trace_label_annotator",
            ),
            models.UniqueConstraint(
                fields=["observation_span", "label", "annotator", "queue_item"],
                condition=Q(deleted=False, observation_span__isnull=False),
                name="unique_score_span_label_annotator",
            ),
            models.UniqueConstraint(
                fields=["trace_session", "label", "annotator", "queue_item"],
                condition=Q(deleted=False, trace_session__isnull=False),
                name="unique_score_session_label_annotator",
            ),
            models.UniqueConstraint(
                fields=["call_execution", "label", "annotator", "queue_item"],
                condition=Q(deleted=False, call_execution__isnull=False),
                name="unique_score_call_label_annotator",
            ),
            models.UniqueConstraint(
                fields=["prototype_run", "label", "annotator", "queue_item"],
                condition=Q(deleted=False, prototype_run__isnull=False),
                name="unique_score_run_label_annotator",
            ),
            models.UniqueConstraint(
                fields=["dataset_row", "label", "annotator", "queue_item"],
                condition=Q(deleted=False, dataset_row__isnull=False),
                name="unique_score_row_label_annotator",
            ),
            # Duplicate constraints for NULL annotator (PostgreSQL NULL != NULL).
            # Kept at the pre-revamp (source, label) grain rather than adding
            # ``queue_item`` here: null-annotator rows are programmatic/auto
            # scores, ``queue_item`` itself can be NULL for them, and NULL ≠
            # NULL in Postgres uniqueness — so a (source, label, queue_item)
            # constraint would silently allow duplicate auto-scores. Keep
            # the strict (source, label) uniqueness for programmatic scores
            # and accept that they aren't per-queue. End-user trace/span feedback
            # is instead one row per signed capability (the Score primary key),
            # so independent respondents must not collide on this constraint.
            models.UniqueConstraint(
                fields=["trace", "label"],
                condition=Q(
                    deleted=False,
                    trace__isnull=False,
                    annotator__isnull=True,
                )
                & ~Q(score_source=ScoreSource.END_USER.value),
                name="unique_score_trace_label_null_annotator",
            ),
            models.UniqueConstraint(
                fields=["observation_span", "label"],
                condition=Q(
                    deleted=False,
                    observation_span__isnull=False,
                    annotator__isnull=True,
                )
                & ~Q(score_source=ScoreSource.END_USER.value),
                name="unique_score_span_label_null_annotator",
            ),
            models.UniqueConstraint(
                fields=["trace_session", "label"],
                condition=Q(
                    deleted=False,
                    trace_session__isnull=False,
                    annotator__isnull=True,
                ),
                name="unique_score_session_label_null_annotator",
            ),
            models.UniqueConstraint(
                fields=["call_execution", "label"],
                condition=Q(
                    deleted=False,
                    call_execution__isnull=False,
                    annotator__isnull=True,
                ),
                name="unique_score_call_label_null_annotator",
            ),
            models.UniqueConstraint(
                fields=["prototype_run", "label"],
                condition=Q(
                    deleted=False,
                    prototype_run__isnull=False,
                    annotator__isnull=True,
                ),
                name="unique_score_run_label_null_annotator",
            ),
            models.UniqueConstraint(
                fields=["dataset_row", "label"],
                condition=Q(
                    deleted=False,
                    dataset_row__isnull=False,
                    annotator__isnull=True,
                ),
                name="unique_score_row_label_null_annotator",
            ),
        ]

    @staticmethod
    def appended_value_history(previous_value, previous_history, previous_at):
        """``previous_history`` plus an entry for the value being superseded.

        Shared with the batched submit path, which already holds the previous row
        and so must not re-read it just to build the same entry.
        """
        history = list(previous_history or [])
        history.append(
            {
                "value": previous_value,
                "at": (previous_at or timezone.now()).isoformat(),
            }
        )
        return history

    @pg_response_save
    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        should_track_value_change = update_fields is None or "value" in update_fields

        if self.pk and not self._state.adding and should_track_value_change:
            try:
                previous = self.__class__.no_workspace_objects.only(
                    "value",
                    "value_history",
                    "created_at",
                    "updated_at",
                    "value_updated_at",
                ).get(pk=self.pk)
            except self.__class__.DoesNotExist:
                previous = None

            if previous is not None:
                # Metadata saves must not make an older review the latest vote.
                self.value_updated_at = previous.value_updated_at
                if previous.value != self.value:
                    self.value_history = self.appended_value_history(
                        previous.value,
                        previous.value_history,
                        previous.updated_at or previous.created_at,
                    )
                    self.value_updated_at = timezone.now()
                    if update_fields is not None:
                        kwargs["update_fields"] = set(update_fields) | {
                            "value_history",
                            "value_updated_at",
                        }

        super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        fk_field = SCORE_SOURCE_FK_MAP.get(self.source_type)
        if not fk_field:
            raise ValidationError(f"Invalid source_type: {self.source_type}")
        if getattr(self, f"{fk_field}_id") is None:
            raise ValidationError(
                f"source_type '{self.source_type}' requires '{fk_field}' to be set."
            )
        # Ensure no other source FK is set
        for _st, field in SCORE_SOURCE_FK_MAP.items():
            if field != fk_field and getattr(self, f"{field}_id") is not None:
                raise ValidationError(
                    f"Only '{fk_field}' should be set for source_type '{self.source_type}', "
                    f"but '{field}' is also set."
                )

    def __str__(self):
        return f"Score: {self.id} ({self.source_type}, label={self.label_id})"

    def get_source_id(self):
        """Return the ID of the populated source FK."""
        fk_field = SCORE_SOURCE_FK_MAP.get(self.source_type)
        if fk_field:
            return getattr(self, f"{fk_field}_id")
        return None
