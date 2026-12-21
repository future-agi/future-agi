import uuid

from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from tfc.utils.base_model import BaseModel
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.services.eval_tasks.selection_failure import SelectionFailure


class RunType(models.TextChoices):
    CONTINUOUS = "continuous", _("Continuous")
    HISTORICAL = "historical", _("Historical")


class RowType(models.TextChoices):
    """The unit of evaluation a task runs on.

    Drives the dispatcher branch in ``process_eval_task`` (PR4) and the
    ``EvalLogger.target_type`` written by the corresponding evaluator
    (PR3/PR4). ``voice_calls`` is reserved for the existing voice pipeline,
    which has its own evaluation flow upstream of ``EvalTask``; the value
    is persisted here so the UI's voice-project tab round-trips on edit.
    """

    SPANS = "spans", _("Spans")
    TRACES = "traces", _("Traces")
    SESSIONS = "sessions", _("Sessions")
    VOICE_CALLS = "voiceCalls", _("Voice Calls")


class EvalTaskStatus(models.TextChoices):
    PENDING = "pending", _("Pending")
    RUNNING = "running", _("Running")
    COMPLETED = "completed", _("Completed")
    FAILED = (
        "failed",
        _("Failed"),
    )
    PAUSED = "paused", _("Paused")
    DELETED = "deleted", _("Deleted")


# What Resume accepts, on every surface that offers it: the unpause endpoint,
# the AI tool, and the task UIs (``isResumableTaskStatus`` in
# ``frontend/src/sections/common/EvalsTasks/task_status.js``). FAILED is
# resumable for the same reason PAUSED is: both leave the entries untouched and
# exit the workflow, so a fresh run reconciles, reaps and drains whatever is
# left. A task fails when one control activity exhausts its retry budget, so
# without FAILED here a brief infrastructure blip strands every remaining entry.
RESUMABLE_TASK_STATUSES = frozenset({EvalTaskStatus.PAUSED, EvalTaskStatus.FAILED})


class EvalTask(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="eval_tasks",
        blank=False,
        null=False,
    )
    name = models.CharField(max_length=255, blank=True, null=True)
    filters = models.JSONField(default=dict, blank=True, null=True)
    sampling_rate = models.FloatField(default=100.0, blank=True, null=True)
    sampling_policy = models.JSONField(default=None, blank=True, null=True)
    run_condition = models.JSONField(default=None, blank=True, null=True)
    weekly_spend_limit_usd = models.DecimalField(
        max_digits=18,
        decimal_places=6,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    webhook_url = models.URLField(
        max_length=2048, blank=True, default="", db_default=""
    )
    webhook_condition = models.JSONField(default=None, blank=True, null=True)
    last_run = models.DateTimeField(blank=True, null=True)
    spans_limit = models.IntegerField(default=1000, blank=True, null=True)
    run_type = models.CharField(
        max_length=255, choices=RunType.choices, blank=True, null=True
    )
    status = models.CharField(
        max_length=255, choices=EvalTaskStatus.choices, blank=True, null=True
    )
    # Store the selector code, not the mutable public copy or the exception text.
    failure_reason = models.CharField(
        max_length=32,
        choices=[(reason.name, reason.name) for reason in SelectionFailure],
        blank=True,
        null=True,
    )
    start_time = models.DateTimeField(blank=True, null=True)
    end_time = models.DateTimeField(blank=True, null=True)
    # Forward watermark for continuous tasks: every in-scope row created at/before
    # this point has been materialized. The reconciler reads it as the lower
    # ``created_at`` bound (so a continuous task never backfills history that
    # pre-dates it) and advances it each pass; persisting it means a task paused
    # for longer than the late-arrival overlap still resumes without a gap.
    continuous_cursor = models.DateTimeField(blank=True, null=True)
    # Eval-config revision (see ``reconciler._evals_revision``) that the last
    # cursor-less full reclassification pass covered. A continuous task runs one
    # full pass per revision; while this matches, every poll is a cheap delta.
    reclassified_evals_revision = models.CharField(max_length=64, blank=True, null=True)
    evals_details = models.JSONField(default=list, blank=True, null=True)
    evals = models.ManyToManyField(
        CustomEvalConfig, related_name="eval_tasks", blank=True, null=True
    )
    failed_spans = models.JSONField(default=list, blank=True, null=True)
    # Unit of evaluation. ``spans`` is the historical default and matches
    # current dispatcher behaviour; ``traces`` and ``sessions`` are wired
    # up in PR4. Stored on every task so the UI's row-type tab survives
    # a round-trip through edit, and so PR4's dispatcher can branch on it.
    row_type = models.CharField(
        max_length=32,
        choices=RowType.choices,
        default=RowType.SPANS,
        db_index=True,
    )

    @property
    def visible_failure_reason(self) -> str | None:
        if self.status != EvalTaskStatus.FAILED or not self.failure_reason:
            return None
        reason = SelectionFailure.__members__.get(self.failure_reason)
        return reason.value if reason is not None else None

    def __str__(self):
        return f"Eval Task {self.id}"

    class Meta:
        db_table = "tracer_eval_task"
        ordering = ["-created_at"]


class EvalTaskCost(models.Model):
    """Append-only evaluator USD cost, once per billable execution.

    Plain IDs deliberately survive result/task deletion. A retry never updates
    cost or incurred_at. NULL cost means unknown, not a free evaluation.
    """

    id = models.BigAutoField(primary_key=True)
    task_id = models.UUIDField()
    entry_id = models.UUIDField()
    billable_run_id = models.UUIDField(unique=True)
    cost = models.DecimalField(max_digits=24, decimal_places=12, null=True)
    incurred_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "tracer_eval_task_cost"
        indexes = [
            models.Index(
                fields=["task_id", "incurred_at"], name="eval_task_cost_week_idx"
            )
        ]


class EvalTaskLogger(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    eval_task = models.ForeignKey(
        EvalTask,
        on_delete=models.CASCADE,
        related_name="eval_task_loggers",
        blank=False,
        null=False,
    )
    offset = models.IntegerField(default=0, blank=True, null=True)
    errors = models.JSONField(default=list, blank=True, null=True)
    spanids_processed = models.JSONField(default=list, blank=True, null=True)
    status = models.CharField(
        max_length=255, choices=EvalTaskStatus.choices, blank=True, null=True
    )
    # Materialized-up-to mark for continuous tasks; null for historical.
    continuous_cursor = models.DateTimeField(blank=True, null=True)

    def __str__(self):
        return f"Eval Task Logger {self.id}"

    class Meta:
        db_table = "tracer_eval_task_logger"
        ordering = ["-created_at"]


MAX_EVAL_RUNS_IN_TASK = 50
EVAL_TASK_LOGGER_LIMIT = 10
