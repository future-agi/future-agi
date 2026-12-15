"""Container-image world inspections: inspect, review, prove and publish as a private release."""

from __future__ import annotations

import uuid

from django.db import models

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from simulate.models.harness_release import HarnessEnvironmentRelease
from tfc.utils.base_model import BaseModel

REVIEW_SECTIONS: tuple[str, ...] = (
    "tables",
    "tools",
    "personal_data",
    "relationships",
)

PERSONAL_DATA_ACTIONS: tuple[str, ...] = (
    "replace_with_generated_data",
    "drop_column",
)

RELEASE_NAME_REGEX = r"^[a-z][a-z0-9_]*$"
RELEASE_NAME_MAX_LENGTH = 128


class HarnessImageWorldInspection(BaseModel):
    """Inspection, human review and verification state for a world built from a container image."""

    class Runtime(models.TextChoices):
        POSTGRES_REST = "postgres_rest", "Postgres + REST"
        POSTGRES_MCP = "postgres_mcp", "Postgres + MCP"
        MYSQL_REST = "mysql_rest", "MySQL + REST"
        MYSQL_MCP = "mysql_mcp", "MySQL + MCP"
        SQLITE_REST = "sqlite_rest", "SQLite + REST"
        SQLITE_MCP = "sqlite_mcp", "SQLite + MCP"

    class Status(models.TextChoices):
        INSPECTED = "inspected", "Inspected"
        BUILDING = "building", "Building"
        PROVED = "proved", "Proved"
        PUBLISHED = "published", "Published"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="harness_image_world_inspections",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="harness_image_world_inspections",
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="harness_image_world_inspections",
    )
    name = models.CharField(max_length=128)
    image_ref = models.CharField(max_length=1024)
    runtime = models.CharField(max_length=32, choices=Runtime.choices)
    probe_source = models.CharField(max_length=32, default="")
    resolved_image_digest = models.CharField(max_length=1100, default="")
    status = models.CharField(
        max_length=24, choices=Status.choices, default=Status.INSPECTED
    )
    tables = models.JSONField(default=list)
    tools = models.JSONField(default=list)
    personal_data = models.JSONField(default=list)
    relationships = models.JSONField(default=list)
    stages = models.JSONField(default=list)
    not_read = models.JSONField(default=list)
    artifact_sources = models.JSONField(default=dict, db_default={})
    reviews = models.JSONField(default=dict)
    checks = models.JSONField(default=dict)
    check_details = models.JSONField(default=dict)
    inspected_at = models.DateTimeField(null=True, blank=True)
    schema_sql = models.TextField(blank=True, default="")
    alk_inspection = models.JSONField(null=True, blank=True)
    design_job = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="image_world_inspections",
    )
    release = models.ForeignKey(
        HarnessEnvironmentRelease,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="image_world_inspections",
    )
    release_digest = models.CharField(max_length=71, null=True, blank=True)
    suite_digest = models.CharField(max_length=71, null=True, blank=True)
    scenario_count = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "simulate_harness_image_world_inspection"
        ordering = ("-created_at",)
        indexes = [
            models.Index(
                fields=["organization", "workspace", "-created_at"],
                name="sim_img_world_org_ws_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.status})"
