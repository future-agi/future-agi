"""Recurring runs of a named suite and the history of each scheduled slot."""

from __future__ import annotations

import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from accounts.models import Organization
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel

MAX_SCHEDULES_PER_ENVIRONMENT = 50
DEFAULT_REGRESSION_THRESHOLD_PTS = 10
MAX_SCHEDULE_TRIALS = 20


class SuiteSchedule(BaseModel):
    """A daily or weekly run of one named suite, pinned to an environment version."""

    class Cadence(models.TextChoices):
        DAILY = "daily", "Daily"
        WEEKLY = "weekly", "Weekly"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    workspace = models.ForeignKey(
        Workspace, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    environment = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.CASCADE,
        related_name="suite_schedules",
    )
    named_suite = models.ForeignKey(
        "simulate.HarnessNamedSuite",
        on_delete=models.CASCADE,
        related_name="schedules",
    )
    environment_version = models.ForeignKey(
        "simulate.HarnessEnvironmentVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    cadence = models.CharField(
        max_length=16, choices=Cadence.choices, default=Cadence.DAILY
    )
    hour_utc = models.PositiveSmallIntegerField(
        default=0, validators=[MaxValueValidator(23)]
    )
    # Monday is 0, as in Python's ``datetime.weekday()``; only weekly schedules use it.
    weekday = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MaxValueValidator(6)]
    )
    trials = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_SCHEDULE_TRIALS)],
    )
    paused = models.BooleanField(default=False)
    regression_threshold_pts = models.PositiveSmallIntegerField(
        default=DEFAULT_REGRESSION_THRESHOLD_PTS,
        validators=[MinValueValidator(1), MaxValueValidator(100)],
    )
    # The newest slot a run was attempted for; the tick never launches a slot at or before it.
    last_slot_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "simulate_suite_schedule"
        indexes = [
            models.Index(
                fields=["environment", "-created_at"],
                name="idx_suite_schedule_env",
            ),
            models.Index(
                fields=["paused", "deleted"],
                name="idx_suite_schedule_active",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(cadence="daily") | Q(weekday__isnull=False),
                name="suite_schedule_weekly_has_weekday",
            ),
        ]


class SuiteScheduleRun(BaseModel):
    """One slot of a schedule: the run it launched, or why it was skipped."""

    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"
        SKIPPED = "skipped", "Skipped"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    schedule = models.ForeignKey(
        SuiteSchedule, on_delete=models.CASCADE, related_name="runs"
    )
    slot_at = models.DateTimeField()
    run = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    test_execution_id = models.UUIDField(null=True, blank=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.RUNNING
    )
    pass_rate = models.PositiveSmallIntegerField(null=True, blank=True)
    previous_pass_rate = models.PositiveSmallIntegerField(null=True, blank=True)
    regression = models.BooleanField(default=False)
    alerted_at = models.DateTimeField(null=True, blank=True)
    skip_reason = models.CharField(max_length=500, blank=True, default="")
    skip_code = models.CharField(max_length=64, blank=True, default="")
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_suite_schedule_run"
        constraints = [
            models.UniqueConstraint(
                fields=["schedule", "slot_at"],
                name="uniq_suite_schedule_run_slot",
            ),
        ]
        indexes = [
            models.Index(
                fields=["schedule", "-slot_at"],
                name="idx_suite_schedule_run_slot",
            ),
            models.Index(fields=["status"], name="idx_suite_schedule_run_status"),
        ]
