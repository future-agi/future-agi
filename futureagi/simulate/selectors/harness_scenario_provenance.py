"""Read-only per-scenario provenance combining persisted batches with historical fallbacks."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TypedDict

from simulate.models import (
    EvidenceImportCase,
    HarnessSuiteMember,
    HostedHarnessJob,
)
from simulate.models.harness_scenario_batches import (
    source_from_evidence_kind,
    source_from_version_origin,
)
from simulate.models.harness_versioning import VersionStatus
from simulate.selectors.harness_scenario_batches import (
    ActorRef,
    ScenarioBatchInfo,
    actor_ref,
    batches_by_scenario,
)


class ScenarioProvenance(TypedDict):
    batch: ScenarioBatchInfo | None
    provenance_source: str | None
    added_by: ActorRef | None
    added_at: str | None


def _empty() -> ScenarioProvenance:
    return ScenarioProvenance(
        batch=None,
        provenance_source=None,
        added_by=None,
        added_at=None,
    )


def scenario_provenance_by_key(
    environment: HostedHarnessJob,
    scenario_keys: Iterable[str],
) -> dict[str, ScenarioProvenance]:
    """Resolve batch, source, added_by and added_at for each key without guessing on legacy rows.

    Precedence: (1) persisted batch/provenance columns on HostedHarnessScenario,
    (2) earliest non-deleted EvidenceImportCase for that scenario_key,
    (3) earliest non-draft HarnessSuiteMember for that scenario_key, (4) nulls.
    """
    wanted = {str(key) for key in scenario_keys if key}
    if not wanted:
        return {}

    found: dict[str, ScenarioProvenance] = {}
    persisted = batches_by_scenario(environment=environment, scenario_keys=wanted)
    for key, item in persisted.items():
        if (
            item["batch"] is not None
            or item["provenance_source"] is not None
            or item["added_by"] is not None
            or item["added_at"] is not None
        ):
            found[key] = ScenarioProvenance(
                batch=item["batch"],
                provenance_source=item["provenance_source"],
                added_by=item["added_by"],
                added_at=item["added_at"],
            )

    remaining = wanted - set(found)
    if remaining:
        import_cases = (
            EvidenceImportCase.no_workspace_objects.filter(
                evidence_import__environment=environment,
                evidence_import__deleted=False,
                deleted=False,
                scenario_key__in=remaining,
            )
            .select_related("evidence_import", "evidence_import__created_by")
            .order_by("scenario_key", "created_at", "id")
            .distinct("scenario_key")
        )
        for case in import_cases:
            evidence_import = case.evidence_import
            normalized_source = source_from_evidence_kind(evidence_import.source_kind)
            found[case.scenario_key] = ScenarioProvenance(
                batch=None,
                provenance_source=(
                    normalized_source.value if normalized_source is not None else None
                ),
                added_by=actor_ref(evidence_import.created_by),
                added_at=case.created_at.isoformat() if case.created_at else None,
            )

    remaining = wanted - set(found)
    if remaining:
        members = (
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version__job=environment,
                suite_version__fix_run__isnull=True,
                suite_version__deleted=False,
                scenario_key__in=remaining,
            )
            .exclude(suite_version__status=VersionStatus.DRAFT)
            .select_related("suite_version", "suite_version__created_by")
            .defer(
                "content",
                "suite_version__documents",
                "suite_version__diff",
                "suite_version__snapshot_diff",
            )
            .order_by(
                "scenario_key",
                "suite_version__version_number",
                "suite_version__updated_at",
                "id",
            )
            .distinct("scenario_key")
        )
        for member in members:
            suite_version = member.suite_version
            normalized_source = source_from_version_origin(suite_version.origin)
            effective_at = suite_version.updated_at or suite_version.created_at
            found[member.scenario_key] = ScenarioProvenance(
                batch=None,
                provenance_source=(
                    normalized_source.value if normalized_source is not None else None
                ),
                added_by=actor_ref(suite_version.created_by),
                added_at=effective_at.isoformat() if effective_at else None,
            )

    return {key: found.get(key) or _empty() for key in wanted}
