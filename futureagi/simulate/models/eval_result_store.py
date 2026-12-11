"""Where answers about saved calls live, apart from the run's own score.

A call's ``eval_outputs`` slot is the run's own score: the run's pass or fail,
its totals and any baseline read it. Nothing here writes that slot.

``SimulateEvalResult`` is one call and one question, from one of two origins:

- an ask's answer, which the ask engine (``simulate.services.ask_engine``)
  writes and reads;
- a run's own verdict that grading again replaced, which
  ``simulate.services.eval_result_store`` writes and reads, so the old verdict
  is not lost.

Each origin has its own nullable columns; the check below requires each
origin's own.
"""

import uuid

from django.conf import settings
from django.db import models

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models.test_execution import CallExecution
from tfc.utils.base_model import BaseModel


class SimulateEvalResult(BaseModel):
    """One call, one question: an ask's answer, or a replaced verdict."""

    class Origin(models.TextChoices):
        # An answer to an ask: one call, one question, one ask.
        ASK = "ask", "An ask's answer"
        # The run's own verdict for one call and question, as it was before
        # grading again replaced it.
        REPLACED_OWN_SCORE = "replaced_own_score", "The run's own score, replaced"

    class State(models.TextChoices):
        ANSWERED = "answered", "Answered"
        UNMEASURED = "unmeasured", "Unmeasured"
        NOT_APPLICABLE = "not_applicable", "Not applicable"
        GRADING_ERROR = "grading_error", "Grading error"
        INFRASTRUCTURE_ERROR = "infrastructure_error", "Infrastructure error"
        CANCELLED = "cancelled", "Cancelled"
        PENDING = "pending", "Pending"
        # Only on a replaced verdict whose stored shape says none of the above.
        UNMAPPED = "unmapped", "Not mapped"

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

    # On a replaced verdict: names the request that replaced it, made inside
    # that request. The unique constraint below is keyed on it (one kept
    # verdict per request, call and question) and the origin check requires it
    # on a replaced row. No code reads it; a person reads it to see what one
    # request replaced.
    replacement_id = models.UUIDField(null=True, blank=True)
    # The slot exactly as it was, and when and by whom it was replaced. Nobody
    # is named when a job, not a person, regraded it. No screen or endpoint
    # reads these yet: they are kept for a person. ``question_key`` is the
    # slot's key, the eval's id, and ``question_definition`` the eval as it
    # stood, so the row stays readable after the eval is removed.
    replaced_verdict = models.JSONField(null=True, blank=True)
    replaced_at = models.DateTimeField(null=True, blank=True)
    replaced_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "simulate_eval_result"
        constraints = [
            # One complete row shape per origin: an ask's answer names its ask
            # and no replacement; a replaced verdict names the request that
            # replaced it, and when, and no ask. The ask engine finds its rows
            # by the ask alone, and the ask's key cascades. The columns stay
            # nullable and this check requires each origin's own.
            models.CheckConstraint(
                condition=models.Q(
                    origin="ask", ask__isnull=False, replacement_id__isnull=True
                )
                | models.Q(
                    origin="replaced_own_score",
                    replaced_at__isnull=False,
                    replacement_id__isnull=False,
                    ask__isnull=True,
                ),
                name="eval_result_origin_names_its_source",
            ),
            models.UniqueConstraint(
                fields=["ask", "call_execution", "question_key"],
                condition=models.Q(origin="ask"),
                name="uniq_eval_result_ask_call_question",
            ),
            models.UniqueConstraint(
                fields=["replacement_id", "call_execution", "question_key"],
                condition=models.Q(origin="replaced_own_score"),
                name="uniq_eval_result_replacement_call_question",
            ),
        ]
