from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models

from accounts.models import Organization
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel

MAX_GRADER_KEY_LENGTH = 255
MAX_OVERRIDE_NOTE_LENGTH = 2000


class RunVerdictOverride(BaseModel):
    """A reviewer's own verdict on one grader's result for one call of a finished run.

    The run and call keys carry no database foreign key: the run and call tables
    are large, and adding one would lock them while it is validated. Django still
    deletes a run's or a call's verdicts with it.

    ``grader_key`` is the key the grader's result is stored under in the call's
    ``eval_outputs`` (an evaluation config id for platform graders). One reviewer
    holds at most one verdict per call and grader; setting it again updates it.
    """

    class Verdict(models.TextChoices):
        PASS = "pass", "Pass"
        FAIL = "fail", "Fail"
        NOT_APPLICABLE = "na", "Not applicable"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    workspace = models.ForeignKey(
        Workspace, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    test_execution = models.ForeignKey(
        "simulate.TestExecution",
        on_delete=models.CASCADE,
        related_name="verdict_overrides",
        db_constraint=False,
    )
    call_execution = models.ForeignKey(
        "simulate.CallExecution",
        on_delete=models.CASCADE,
        related_name="verdict_overrides",
        db_constraint=False,
    )
    grader_key = models.CharField(max_length=MAX_GRADER_KEY_LENGTH)
    eval_config = models.ForeignKey(
        "simulate.SimulateEvalConfig",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="The evaluation config behind grader_key, when it is one",
    )
    verdict = models.CharField(max_length=8, choices=Verdict.choices)
    note = models.TextField(blank=True, default="")
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="+",
    )

    class Meta:
        db_table = "simulate_run_verdict_override"
        constraints = [
            models.UniqueConstraint(
                fields=["call_execution", "grader_key", "reviewer"],
                name="uniq_run_verdict_override",
            ),
        ]
        indexes = [
            models.Index(
                fields=["test_execution", "grader_key"],
                name="idx_run_override_run_grader",
            ),
        ]
