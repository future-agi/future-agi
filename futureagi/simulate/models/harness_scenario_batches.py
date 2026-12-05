from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models.evidence_import import EvidenceImport
from simulate.models.harness_versioning import VersionOrigin
from tfc.utils.base_model import BaseModel

MAX_BATCH_LABEL_LENGTH = 255
UNBATCHED_GROUP_LABEL = "Unbatched"
UNBATCHED_GROUP_KEY = "__unbatched__"


class ScenarioSource(models.TextChoices):
    DERIVED = "derived", "Derived"
    MANUAL = "manual", "By hand"
    CHAT = "chat", "Chat"
    EXTEND = "extend", "Extended"
    REBUILD = "rebuild", "Rebuild"
    SESSION = "session", "Session"
    CALL = "call", "Call"
    TRACE = "trace", "Trace"
    TRANSCRIPT = "transcript", "Transcript"
    DATASET = "dataset", "Dataset"
    EPOCH = "epoch", "Epoch"
    RELEASE = "release", "Release"
    BACKFILL = "backfill", "Backfill"


_VERSION_ORIGIN_TO_SOURCE: dict[str, ScenarioSource] = {
    VersionOrigin.AUTHORING: ScenarioSource.DERIVED,
    VersionOrigin.MANUAL: ScenarioSource.MANUAL,
    VersionOrigin.CHAT: ScenarioSource.CHAT,
    VersionOrigin.EXTEND: ScenarioSource.EXTEND,
    VersionOrigin.NUDGE: ScenarioSource.REBUILD,
    VersionOrigin.FIX: ScenarioSource.EPOCH,
    VersionOrigin.RELEASE: ScenarioSource.RELEASE,
    VersionOrigin.BACKFILL: ScenarioSource.BACKFILL,
}

_EVIDENCE_KIND_TO_SOURCE: dict[str, ScenarioSource] = {
    EvidenceImport.SourceKind.SESSION: ScenarioSource.SESSION,
    EvidenceImport.SourceKind.CALL: ScenarioSource.CALL,
    EvidenceImport.SourceKind.TRACE: ScenarioSource.TRACE,
    EvidenceImport.SourceKind.TRANSCRIPT: ScenarioSource.TRANSCRIPT,
    EvidenceImport.SourceKind.DATASET: ScenarioSource.DATASET,
}


def source_from_version_origin(origin: str | None) -> ScenarioSource | None:
    if not origin:
        return None
    return _VERSION_ORIGIN_TO_SOURCE.get(origin)


def source_from_evidence_kind(source_kind: str | None) -> ScenarioSource | None:
    if not source_kind:
        return None
    return _EVIDENCE_KIND_TO_SOURCE.get(source_kind)


class HarnessScenarioBatch(BaseModel):
    """A provenance group recording who added a batch of scenarios, how, and when."""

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
        related_name="scenario_batches",
        db_index=False,
    )
    source = models.CharField(max_length=24, choices=ScenarioSource.choices)
    label = models.CharField(
        max_length=MAX_BATCH_LABEL_LENGTH, blank=True, default="", db_default=""
    )
    suite_version = models.ForeignKey(
        "simulate.HarnessSuiteVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    evidence_import = models.ForeignKey(
        "simulate.EvidenceImport",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "simulate_harness_scenario_batch"
        indexes = [
            models.Index(
                fields=["environment", "-created_at"],
                name="idx_hbatch_env_created",
            ),
        ]
