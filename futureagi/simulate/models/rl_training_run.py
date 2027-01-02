"""A trainer's labelled run grouping attempts across sessions or hosted-agent runs.

Not CDC-mirrored. Created when a session or hosted-agent run names a ``training_run``;
``trains`` is fixed by that first attempt ("model" for outside-agent sessions, "agent"
for hosted-agent runs) and cannot be mixed.
"""

from __future__ import annotations

import uuid

from django.db import models
from django.db.models import Q

from accounts.models import Organization
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel


class RlTrainingRun(BaseModel):
    class Trains(models.TextChoices):
        MODEL = "model", "Model"
        AGENT = "agent", "Agent"

    class State(models.TextChoices):
        RUNNING = "running", "Running"
        FINISHED = "finished", "Finished"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    workspace = models.ForeignKey(
        Workspace, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # Set for user-built environments; None for ready catalogue environments.
    environment = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    # Set for ready catalogue environments; None for user-built environments.
    suite_release = models.ForeignKey(
        "simulate.HarnessSuiteRelease",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # "env:<id>" or "release:<id>": unique key per environment target.
    target_key = models.CharField(max_length=80)
    name = models.CharField(max_length=128)
    trains = models.CharField(max_length=16, choices=Trains.choices)
    # The trainer key of the run's first session or hosted run.
    api_key = models.ForeignKey(
        OrgApiKey, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    state = models.CharField(
        max_length=16, choices=State.choices, default=State.RUNNING
    )
    last_round = models.IntegerField(null=True, blank=True)
    last_checkpoint = models.CharField(max_length=128, blank=True, default="")
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_rl_training_run"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "workspace", "target_key", "name"],
                condition=Q(deleted=False, workspace__isnull=False),
                name="uq_rl_training_run_name_ws",
            ),
            models.UniqueConstraint(
                fields=["organization", "target_key", "name"],
                condition=Q(deleted=False, workspace__isnull=True),
                name="uq_rl_training_run_name_org",
            ),
        ]
