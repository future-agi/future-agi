"""Database models for workspace settings as code."""

from __future__ import annotations

import uuid

from django.db import models

from tfc.utils.base_model import BaseModel
from workspace_config.types import PlanOrigin, PlanStatus, SettingKind


def format_plan_ref(plan_id: uuid.UUID) -> str:
    """Return the canonical short reference ``plan-xxxxxxxx`` for a plan UUID."""
    return f"plan-{plan_id.hex[:8]}"


class ConfigPlan(BaseModel):
    """One stored, reviewable, and applicable workspace settings plan."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="workspace_config_plans",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="config_plans",
    )
    origin = models.CharField(
        max_length=16,
        choices=PlanOrigin.choices,
        default=PlanOrigin.FILE,
    )
    source_label = models.CharField(max_length=255, blank=True, default="")
    source_workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="promoted_config_plans",
    )
    source_plan = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="derived_plans",
    )
    document = models.JSONField(default=dict)
    changes = models.JSONField(default=list)
    results = models.JSONField(default=list)
    status = models.CharField(
        max_length=24,
        choices=PlanStatus.choices,
        default=PlanStatus.PENDING,
    )
    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_config_plans",
    )
    applied_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="applied_config_plans",
    )
    apply_started_at = models.DateTimeField(null=True, blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(
                fields=["workspace", "-created_at"],
                name="wc_plan_ws_created_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace"],
                condition=models.Q(status=PlanStatus.APPLYING, deleted=False),
                name="one_applying_plan_per_workspace",
            ),
        ]

    @property
    def ref(self) -> str:
        return format_plan_ref(self.id)

    def __str__(self) -> str:
        return f"{self.ref} ({self.workspace_id}, {self.status})"


class ManagedSetting(BaseModel):
    """State record of one resource managed by settings as code in a workspace."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="managed_settings",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="managed_settings",
    )
    kind = models.CharField(max_length=32, choices=SettingKind.choices)
    key = models.CharField(max_length=200)
    object_id = models.UUIDField()
    applied_spec = models.JSONField(default=dict)
    applied_hash = models.CharField(max_length=64)
    last_plan = models.ForeignKey(
        ConfigPlan,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="managed_settings",
    )

    class Meta:
        ordering = ("kind", "key")
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "kind", "key"],
                condition=models.Q(deleted=False),
                name="one_managed_setting_per_key",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind}/{self.key} ({self.workspace_id})"
