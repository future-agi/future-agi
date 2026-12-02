"""Where answers about saved calls live, apart from the run's own score.

A call's ``eval_outputs`` slot is the run's own score: the run's pass or fail,
its totals and any baseline read it. Nothing here writes that slot.

``SimulateEvalResult`` is one call and one question of one ask. The table holds
only what the ask engine (``simulate.services.ask_engine``) writes or reads. It
is named for results, not for asks only, and ``origin`` is a column already, so
another origin (a run's own verdict that grading again replaced) can add its
own nullable columns and widen the check below without touching these rows.
"""

import uuid

from django.db import models

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models.test_execution import CallExecution
from tfc.utils.base_model import BaseModel


class SimulateEvalResult(BaseModel):
    """One call, one question: an ask's answer."""

    class Origin(models.TextChoices):
        # An answer to an ask: one call, one question, one ask. The only origin
        # for now.
        ASK = "ask", "An ask's answer"

    class State(models.TextChoices):
        ANSWERED = "answered", "Answered"
        UNMEASURED = "unmeasured", "Unmeasured"
        NOT_APPLICABLE = "not_applicable", "Not applicable"
        GRADING_ERROR = "grading_error", "Grading error"
        INFRASTRUCTURE_ERROR = "infrastructure_error", "Infrastructure error"
        CANCELLED = "cancelled", "Cancelled"
        PENDING = "pending", "Pending"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    origin = models.CharField(max_length=32, choices=Origin.choices)
    # Results go with their call, and so with their run.
    call_execution = models.ForeignKey(
        CallExecution, on_delete=models.CASCADE, related_name="eval_results"
    )
    # ``question_key`` names the question inside its ask; ``question_definition``
    # is the question as sent, so the row is graded as it was launched.
    question_key = models.CharField(max_length=255)
    question_definition = models.JSONField(null=True, blank=True)
    state = models.CharField(max_length=32, choices=State.choices)
    cause = models.CharField(max_length=64, blank=True, default="")
    label = models.TextField(null=True, blank=True)
    score = models.FloatField(null=True, blank=True)
    reason = models.TextField(null=True, blank=True)
    # Nullable so a later origin with no ask needs no column change; the check
    # below requires it on every ``ask`` row.
    ask = models.ForeignKey(
        "simulate.SimulateAsk",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="results",
    )
    # A hash of what decided the answer: the template and its version, the
    # model, the criteria as sent, the labels, the kinds read, the reader's
    # version. The readable parts are on the ask.
    question_version = models.CharField(max_length=64, null=True, blank=True)
    confidence = models.FloatField(null=True, blank=True)
    # Per kind read: where it came from, a digest of the exact content sent,
    # and any cut or mark.
    evidence = models.JSONField(null=True, blank=True)
    # The evaluator's own log row, which carries the template version and the
    # charge.
    evaluator_log_id = models.UUIDField(null=True, blank=True)
    # When a grading task took the row; a second delivery finds it taken.
    claimed_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_eval_result"
        constraints = [
            # An ask's answer names its ask. A later origin widens this check
            # and loosens no column.
            models.CheckConstraint(
                condition=models.Q(origin="ask", ask__isnull=False),
                name="eval_result_origin_names_its_source",
            ),
            models.UniqueConstraint(
                fields=["ask", "call_execution", "question_key"],
                condition=models.Q(origin="ask"),
                name="uniq_eval_result_ask_call_question",
            ),
        ]
