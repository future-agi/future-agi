"""A blind test evaluation of an outside trainer's checkpoint.

Not CDC-mirrored. One row per evaluation: the organization, the lock or ready release whose
test split it scores, the checkpoint endpoint (its key kept as a stored secret), and the
counts a trainer reads back. ``policy_only`` evaluations also keep one row per (test task,
trial); a trainer never sees a task.
"""

from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from accounts.models import Organization
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel


class RlEvaluation(BaseModel):
    class Mode(models.TextChoices):
        POLICY_ONLY = "policy_only", "Policy only"
        HOSTED_AGENT = "hosted_agent", "Hosted agent"

    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELED = "canceled", "Canceled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    workspace = models.ForeignKey(
        Workspace, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    mode = models.CharField(max_length=16, choices=Mode.choices)
    state = models.CharField(
        max_length=16, choices=State.choices, default=State.PENDING
    )
    checkpoint_id = models.CharField(max_length=128)
    # The name the caller used for the environment.
    env_name = models.CharField(max_length=255)
    # None for a ready environment scored straight from the catalogue.
    locked_version = models.ForeignKey(
        "simulate.HarnessLockedVersion",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    environment_release = models.ForeignKey(
        "simulate.HarnessEnvironmentRelease",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    suite_release = models.ForeignKey(
        "simulate.HarnessSuiteRelease",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # "lock:<id>" or "release:<id>": dedupe and the caps key on it, so it outlives a release
    # that is removed from the catalogue.
    target_key = models.CharField(max_length=80)
    # The key that started it: disabling or deleting it stops the evaluation.
    api_key = models.ForeignKey(
        OrgApiKey, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    policy_base_url = models.CharField(max_length=2048)
    policy_model = models.CharField(max_length=200, blank=True, default="")
    # The ``HostedHarnessSecret`` holding the checkpoint's key; "" once it is deleted.
    policy_secret = models.CharField(max_length=255, blank=True, default="")
    agent_prompt = models.TextField(blank=True, default="")
    trials = models.PositiveSmallIntegerField()
    test_tasks = models.PositiveIntegerField()
    run = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    idempotency_key = models.CharField(max_length=255, blank=True, default="")
    request_digest = models.CharField(max_length=64)
    total = models.PositiveIntegerField(default=0)
    graded = models.PositiveIntegerField(default=0)
    passed = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    ungraded_by = models.JSONField(default=dict, blank=True)
    # A code only, never free text.
    stop_reason = models.CharField(max_length=32, blank=True, default="")
    # What it scored: {"environment": {name, digest}, "suite": {name, digest}}.
    release = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    deadline_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    training_run = models.ForeignKey(
        "simulate.RlTrainingRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="evaluations",
    )
    source_run = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="source_evaluations",
    )
    auto_started = models.BooleanField(default=False, db_default=False)
    # Ordered CLI harness names evaluated on this run; [] means the environment's own agent.
    harnesses = models.JSONField(default=list, db_default=[], blank=True)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "simulate_rl_evaluation"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "workspace", "idempotency_key"],
                condition=~Q(idempotency_key=""),
                nulls_distinct=False,
                name="uq_rleval_idempotency",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "target_key", "checkpoint_id"],
                name="idx_rleval_dedupe",
            ),
            models.Index(fields=["state"], name="idx_rleval_state"),
        ]


class RlEvaluationTrial(BaseModel):
    """One (test task, trial) of a ``policy_only`` evaluation, played as its own RL session."""

    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        GRADED = "graded", "Graded"
        UNGRADED = "ungraded", "Ungraded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    evaluation = models.ForeignKey(
        RlEvaluation, on_delete=models.CASCADE, related_name="trial_rows"
    )
    task = models.CharField(max_length=255)
    trial_index = models.PositiveSmallIntegerField()
    state = models.CharField(
        max_length=16, choices=State.choices, default=State.PENDING
    )
    # Platform-failure attempts; waits for capacity or admissions do not count.
    attempts = models.PositiveSmallIntegerField(default=0)
    # Checkpoint 429 waits; once spent, a busy checkpoint ends the trial as its fault.
    busy_waits = models.PositiveSmallIntegerField(default=0)
    not_before = models.DateTimeField(null=True, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    session = models.ForeignKey(
        "simulate.RlSession",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    reward = models.FloatField(null=True, blank=True)
    ungraded_code = models.CharField(max_length=32, blank=True, default="")
    # When the checkpoint was first sent this trial's test prompt. Once any trial of an
    # evaluation has one, the evaluation keeps its place under the caps whatever happens next.
    checkpoint_asked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_rl_evaluation_trial"
        constraints = [
            models.UniqueConstraint(
                fields=["evaluation", "task", "trial_index"], name="uq_rleval_trial"
            ),
        ]
        indexes = [
            models.Index(fields=["evaluation", "state"], name="idx_rleval_trial_state"),
        ]
