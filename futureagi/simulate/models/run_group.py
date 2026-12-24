from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.constants.live_view import RunGroupMemberStatus
from tfc.utils.base_model import BaseModel

MAX_RUN_GROUP_ENVIRONMENTS = 20


class SimulationRunGroup(BaseModel):
    """Idempotent multi-environment simulation launch group."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="simulation_run_groups",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="simulation_run_groups",
        null=True,
        blank=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    idempotency_key = models.CharField(max_length=255)
    request_digest = models.CharField(max_length=71)
    member_count = models.PositiveSmallIntegerField()

    class Meta:
        db_table = "simulate_run_group"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="uniq_run_group_org_idempotency",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    member_count__gte=1,
                    member_count__lte=MAX_RUN_GROUP_ENVIRONMENTS,
                ),
                name="run_group_member_count_1_20",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "workspace", "-created_at"],
                name="idx_rungroup_org_ws_created",
            ),
        ]


class SimulationRunGroupMember(BaseModel):
    """Ordered member slot in a SimulationRunGroup, including fenced launch ownership."""

    class LaunchState(models.TextChoices):
        DISPATCHING = "dispatching", "Dispatching"
        QUEUED = RunGroupMemberStatus.QUEUED.value, "Queued"
        FAILED = RunGroupMemberStatus.FAILED.value, "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group = models.ForeignKey(
        SimulationRunGroup,
        on_delete=models.CASCADE,
        related_name="members",
    )
    position = models.PositiveSmallIntegerField()
    requested_environment_id = models.UUIDField()
    environment = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="run_group_memberships",
    )
    environment_name = models.CharField(max_length=255, blank=True, default="")
    job = models.OneToOneField(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="run_group_member",
    )
    launch_status = models.CharField(
        max_length=16,
        choices=LaunchState.choices,
        default=LaunchState.DISPATCHING,
    )
    claim_token = models.UUIDField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=128, blank=True, default="")
    error_message = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        db_table = "simulate_run_group_member"
        ordering = ("position",)
        constraints = [
            models.UniqueConstraint(
                fields=["group", "position"],
                name="uniq_run_group_member_position",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    position__gte=1,
                    position__lte=MAX_RUN_GROUP_ENVIRONMENTS,
                ),
                name="run_group_member_position_1_20",
            ),
        ]
