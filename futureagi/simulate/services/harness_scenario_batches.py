"""Write services for per-scenario batch provenance."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from simulate.models.evidence_import import EvidenceImport, EvidenceImportCase
from simulate.models.harness_scenario_batches import (
    MAX_BATCH_LABEL_LENGTH,
    HarnessScenarioBatch,
    ScenarioSource,
    source_from_evidence_kind,
    source_from_version_origin,
)
from simulate.models.harness_versioning import HarnessSuiteMember, HarnessSuiteVersion
from simulate.models.hosted_harness import HostedHarnessJob, HostedHarnessScenario
from simulate.services.hosted_harness import HostedHarnessError

__all__ = [
    "MAX_BATCH_LABEL_LENGTH",
    "attach_scenarios_to_batch",
    "create_scenario_batch",
    "record_suite_version_batches",
    "source_from_evidence_kind",
    "source_from_version_origin",
]


def _validate_source(source: str) -> str:
    if source not in ScenarioSource.values:
        raise HostedHarnessError(
            "scenario_batch_invalid",
            f"Unsupported scenario source: {source}",
            status_code=400,
        )
    return source


def _clean_label(label: str) -> str:
    cleaned = str(label or "").strip()
    if len(cleaned) > MAX_BATCH_LABEL_LENGTH:
        raise HostedHarnessError(
            "scenario_batch_invalid",
            f"Batch label can be at most {MAX_BATCH_LABEL_LENGTH} characters",
            status_code=400,
        )
    return cleaned


def create_scenario_batch(
    *,
    environment: HostedHarnessJob,
    source: str,
    label: str = "",
    suite_version: HarnessSuiteVersion | None = None,
    evidence_import: EvidenceImport | None = None,
    created_by: Any = None,
    scenario_keys: Iterable[str] = (),
    added_at: datetime | None = None,
) -> HarnessScenarioBatch:
    """Create a scenario provenance batch and optionally link scenarios to it."""
    validated_source = _validate_source(source)
    cleaned_label = _clean_label(label)
    keys = list(
        dict.fromkeys(str(key).strip() for key in scenario_keys if str(key).strip())
    )

    with transaction.atomic():
        batch = HarnessScenarioBatch.no_workspace_objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            source=validated_source,
            label=cleaned_label,
            suite_version=suite_version,
            evidence_import=evidence_import,
            created_by=created_by,
        )
        if keys:
            attach_scenarios_to_batch(
                batch=batch,
                scenario_keys=keys,
                added_by=created_by,
                added_at=added_at or batch.created_at,
            )
    return batch


def attach_scenarios_to_batch(
    *,
    batch: HarnessScenarioBatch,
    scenario_keys: Iterable[str],
    added_by: Any = None,
    added_at: datetime | None = None,
) -> int:
    """Link existing scenarios in ``batch.environment`` to ``batch`` in one bulk update."""
    keys = list(
        dict.fromkeys(str(key).strip() for key in scenario_keys if str(key).strip())
    )
    if not keys:
        return 0

    timestamp = added_at or batch.created_at or timezone.now()
    actor = added_by if added_by is not None else batch.created_by
    return HostedHarnessScenario.no_workspace_objects.filter(
        job_id=batch.environment_id,
        scenario_key__in=keys,
    ).update(
        batch=batch,
        provenance_source=batch.source,
        added_by=actor,
        added_at=timestamp,
        updated_at=timezone.now(),
    )


def record_suite_version_batches(
    *,
    suite_version: HarnessSuiteVersion,
    paired_rows: Sequence[HostedHarnessScenario],
) -> list[HarnessScenarioBatch]:
    """Assign provenance batches to newly introduced scenarios when a suite version lands."""
    if suite_version.fix_run_id is not None:
        return []

    parent_keys = (
        set(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=suite_version.parent_id
            ).values_list("scenario_key", flat=True)
        )
        if suite_version.parent_id is not None
        else set()
    )
    introduced_by_key = {
        row.scenario_key: row
        for row in paired_rows
        if row.scenario_key not in parent_keys
    }
    if not introduced_by_key:
        return []

    environment = suite_version.job
    effective_at = suite_version.updated_at or suite_version.created_at
    created_batches: list[HarnessScenarioBatch] = []

    import_cases = (
        EvidenceImportCase.no_workspace_objects.filter(
            evidence_import__environment_id=environment.id,
            evidence_import__deleted=False,
            deleted=False,
            scenario_key__in=list(introduced_by_key),
        )
        .select_related("evidence_import", "evidence_import__created_by")
        .order_by("scenario_key", "-created_at", "-id")
        .distinct("scenario_key")
    )

    imports_by_id: dict[UUID, EvidenceImport] = {}
    keys_by_import: dict[UUID, list[str]] = {}
    for case in import_cases:
        evidence_import = case.evidence_import
        imports_by_id[evidence_import.id] = evidence_import
        keys_by_import.setdefault(evidence_import.id, []).append(case.scenario_key)

    assigned_keys: set[str] = set()
    for import_id, keys in keys_by_import.items():
        evidence_import = imports_by_id[import_id]
        source = (
            source_from_evidence_kind(evidence_import.source_kind)
            or ScenarioSource.MANUAL
        )
        actor = evidence_import.created_by or suite_version.created_by
        label = (evidence_import.suite or "")[:MAX_BATCH_LABEL_LENGTH]
        batch = create_scenario_batch(
            environment=environment,
            source=source,
            label=label,
            suite_version=suite_version,
            evidence_import=evidence_import,
            created_by=actor,
            scenario_keys=keys,
            added_at=effective_at,
        )
        created_batches.append(batch)
        assigned_keys.update(keys)
        for key in keys:
            row = introduced_by_key[key]
            row.batch = batch
            row.provenance_source = batch.source
            row.added_by = actor
            row.added_at = effective_at or batch.created_at

    remaining_keys = [key for key in introduced_by_key if key not in assigned_keys]
    if remaining_keys:
        source = (
            source_from_version_origin(suite_version.origin) or ScenarioSource.DERIVED
        )
        label = (suite_version.summary or "")[:MAX_BATCH_LABEL_LENGTH]
        batch = create_scenario_batch(
            environment=environment,
            source=source,
            label=label,
            suite_version=suite_version,
            created_by=suite_version.created_by,
            scenario_keys=remaining_keys,
            added_at=effective_at,
        )
        created_batches.append(batch)
        for key in remaining_keys:
            row = introduced_by_key[key]
            row.batch = batch
            row.provenance_source = batch.source
            row.added_by = suite_version.created_by
            row.added_at = effective_at or batch.created_at

    return created_batches
