"""Public benchmark import workflow and org-scoped private benchmark listings.

Locked benchmark releases reuse ``HarnessEnvironmentRelease``, ``HarnessSuiteRelease``,
``HostedHarnessJob``, ``HarnessEnvironmentVersion``, ``HarnessSuiteVersion``, and
``HarnessLockedVersion`` — never a parallel release table.
"""

from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models

from accounts.models import Organization
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel


class BenchmarkImportStatus(models.TextChoices):
    CONFIGURED = "configured", "Configured"
    CHECKING_PARITY = "checking_parity", "Checking parity"
    PARITY_FAILED = "parity_failed", "Parity failed"
    PARITY_PASSED = "parity_passed", "Parity passed"
    LOCKING = "locking", "Locking"
    LOCKED = "locked", "Locked"


class BenchmarkTaskSelectionMode(models.TextChoices):
    ALL = "all", "All"
    SUBSET = "subset", "Subset"


class BenchmarkAccessStatus(models.TextChoices):
    AVAILABLE = "available", "Available"
    NEEDS_ACCESS = "needs_access", "Needs access"
    COMING_SOON = "coming_soon", "Coming soon"


# Private repo listings are either connected ("available") or awaiting repo access ("needs_access");
# keeping this tuple pinned to the 0145 migration avoids a no-op AlterField on that table.
_PRIVATE_BENCHMARK_ACCESS_CHOICES = [
    ("available", "Available"),
    ("needs_access", "Needs access"),
]


class HarnessPrivateBenchmarkListing(BaseModel):
    """Org-scoped private repository benchmark listing (access-gated until connected)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="harness_private_benchmark_listings",
    )
    benchmark_id = models.CharField(max_length=128, db_index=True)
    name = models.CharField(max_length=255)
    upstream = models.CharField(max_length=255)
    upstream_url = models.CharField(max_length=512, blank=True, default="")
    license = models.CharField(max_length=64, default="Proprietary")
    default_revision = models.CharField(max_length=128, default="v1.0.0")
    upstream_total_tasks = models.PositiveIntegerField(default=60)
    domain = models.CharField(max_length=64, default="support")
    access_status = models.CharField(
        max_length=32,
        choices=_PRIVATE_BENCHMARK_ACCESS_CHOICES,
        default=BenchmarkAccessStatus.NEEDS_ACCESS,
    )
    access_note = models.CharField(
        max_length=512,
        blank=True,
        default="Private repository benchmark. Connect repository access before importing.",
    )

    class Meta:
        db_table = "simulate_harness_private_benchmark_listing"
        ordering = ("created_at", "id")
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "benchmark_id"],
                name="uniq_hprivbench_org_bench_id",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.organization_id}:{self.benchmark_id} ({self.access_status})"


class HarnessBenchmarkImport(BaseModel):
    """Tracks the 4-step import of a public benchmark into a locked environment release."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="harness_benchmark_imports",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="harness_benchmark_imports",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    benchmark_id = models.CharField(max_length=128, db_index=True)
    upstream_revision = models.CharField(max_length=128)
    release_id = models.CharField(max_length=160)
    name = models.CharField(max_length=255)
    status = models.CharField(
        max_length=32,
        choices=BenchmarkImportStatus.choices,
        default=BenchmarkImportStatus.CONFIGURED,
        db_index=True,
    )
    task_selection_mode = models.CharField(
        max_length=16,
        choices=BenchmarkTaskSelectionMode.choices,
        default=BenchmarkTaskSelectionMode.ALL,
    )
    is_subset = models.BooleanField(default=False)
    subset_label = models.CharField(max_length=255, blank=True, default="")
    selected_task_ids = models.JSONField(default=list)
    upstream_total_tasks = models.PositiveIntegerField(default=0)
    repeats = models.PositiveSmallIntegerField(default=1)
    splits = models.JSONField(default=dict)
    test_only = models.BooleanField(default=False)
    runtime_config = models.JSONField(default=dict)
    parity_report = models.JSONField(null=True, blank=True)
    parity_matched = models.BooleanField(default=False)
    parity_job = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="benchmark_parity_imports",
    )
    lock_job = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="benchmark_lock_imports",
    )
    job_failure = models.JSONField(null=True, blank=True)
    locked_environment_release = models.ForeignKey(
        "simulate.HarnessEnvironmentRelease",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="benchmark_imports",
    )
    locked_suite_release = models.ForeignKey(
        "simulate.HarnessSuiteRelease",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="benchmark_imports",
    )
    environment_job = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="benchmark_imports",
    )
    supersedes_environment = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="superseded_by_benchmark_imports",
    )
    locked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_harness_benchmark_import"
        ordering = ("-created_at",)
        indexes = [
            models.Index(
                fields=["organization", "workspace", "status"],
                name="idx_hbenchimp_org_ws_status",
            ),
            models.Index(
                fields=["organization", "benchmark_id"],
                name="idx_hbenchimp_org_bench",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.benchmark_id}@{self.upstream_revision} ({self.status})"
