"""RL catalog entry metadata table seeded idempotently from ALK's catalog manifest.

Not CDC-mirrored. Stores queryable license, domain, and verified task-count metadata for
both commercially clean hosted bundles and BYO-only entries. Platform reads ALK's exported
``rl_catalog_manifest.json`` and never recomputes task counts.
"""

from __future__ import annotations

import uuid

from django.db import models

HOSTABLE_CORPUS_LICENSES: frozenset[str] = frozenset(
    {
        "Apache-2.0",
        "MIT",
        "CC0-1.0",
        "CC-BY-4.0",
        "CC-BY-SA-4.0",
        "LicenseRef-FutureAGI-Synthetic",
    }
)
HOSTABLE_CATALOG_LICENSES: frozenset[str] = HOSTABLE_CORPUS_LICENSES


class RlCatalogEntry(models.Model):
    """One seeded RL catalog entry (hosted or BYO-only) keyed by canonical bundle name."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=128, unique=True)
    spdx = models.CharField(max_length=64, db_index=True)
    commercial_use = models.BooleanField(default=False, db_default=False, db_index=True)
    license_text_sha256 = models.CharField(max_length=64, blank=True, default="")
    attribution = models.TextField(blank=True, default="")
    evaluation_only = models.BooleanField(default=False, db_default=False)
    domain = models.CharField(max_length=64, blank=True, default="", db_index=True)
    module = models.CharField(max_length=64, blank=True, default="")
    backed_task_count = models.PositiveIntegerField(default=0, db_default=0)
    upstream_total_tasks = models.PositiveIntegerField(default=0, db_default=0)
    split_counts = models.JSONField(default=dict)
    environment_digest = models.CharField(max_length=128, blank=True, default="")
    suite_digest = models.CharField(max_length=128, blank=True, default="")
    alk_commit = models.CharField(max_length=64, blank=True, default="")
    sealed_at = models.DateTimeField(null=True, blank=True)
    suite = models.ForeignKey(
        "simulate.HarnessSuiteRelease",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="rl_catalog_entries",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "simulate_rl_catalog_entry"
        ordering = ("name",)

    @property
    def is_commercially_clean_hosted(self) -> bool:
        return bool(self.commercial_use and self.spdx in HOSTABLE_CATALOG_LICENSES)

    @property
    def license_label(self) -> str:
        return (
            "Commercially Clean Hosted"
            if self.is_commercially_clean_hosted
            else "BYO Required"
        )

    def __str__(self) -> str:
        return f"{self.name} ({self.spdx} · {self.license_label})"
