"""Read-only selectors for per-scenario batch provenance."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, TypedDict

from simulate.models.harness_scenario_batches import (
    UNBATCHED_GROUP_KEY,
    UNBATCHED_GROUP_LABEL,
    HarnessScenarioBatch,
    ScenarioSource,
)
from simulate.models.hosted_harness import HostedHarnessJob, HostedHarnessScenario


class ActorRef(TypedDict):
    id: str
    name: str


class ScenarioBatchInfo(TypedDict):
    id: str
    label: str
    source: str
    version_label: str | None
    added_by: ActorRef | None
    added_at: str | None


class ScenarioBatchProvenance(TypedDict):
    batch: ScenarioBatchInfo | None
    provenance_source: str | None
    added_by: ActorRef | None
    added_at: str | None


def actor_ref(user: Any) -> ActorRef | None:
    if user is None:
        return None
    return ActorRef(
        id=str(user.id),
        name=str(getattr(user, "name", "") or ""),
    )


def _version_label(suite_version: Any) -> str | None:
    if suite_version is None:
        return None
    version_number = getattr(suite_version, "version_number", None)
    return f"v{version_number}" if version_number is not None else None


def batch_info_from_model(batch: HarnessScenarioBatch) -> ScenarioBatchInfo:
    return ScenarioBatchInfo(
        id=str(batch.id),
        label=batch.label,
        source=batch.source,
        version_label=_version_label(batch.suite_version),
        added_by=actor_ref(batch.created_by),
        added_at=batch.created_at.isoformat() if batch.created_at else None,
    )


def batch_display_label(
    batch: HarnessScenarioBatch | Mapping[str, Any] | None,
) -> str:
    if batch is None:
        return UNBATCHED_GROUP_LABEL
    if isinstance(batch, Mapping):
        label = str(batch.get("label") or "").strip()
        source = str(batch.get("source") or "").strip()
    else:
        label = str(batch.label or "").strip()
        source = str(batch.source or "").strip()
    if label:
        return label
    try:
        return ScenarioSource(source).label
    except ValueError:
        return source or UNBATCHED_GROUP_LABEL


def batches_by_scenario(
    *,
    environment: HostedHarnessJob,
    scenario_keys: Iterable[str],
) -> dict[str, ScenarioBatchProvenance]:
    """Persisted batch and provenance fields for each requested scenario key."""
    wanted = list(dict.fromkeys(str(key) for key in scenario_keys if key))
    if not wanted:
        return {}

    rows = HostedHarnessScenario.no_workspace_objects.filter(
        job=environment,
        scenario_key__in=wanted,
    ).select_related("batch", "batch__suite_version", "batch__created_by", "added_by")

    provenance: dict[str, ScenarioBatchProvenance] = {}
    for row in rows:
        batch = row.batch
        batch_info = batch_info_from_model(batch) if batch is not None else None
        source = (
            row.provenance_source or (batch.source if batch is not None else "") or None
        )
        added_by = actor_ref(row.added_by) or (
            batch_info["added_by"] if batch_info is not None else None
        )
        added_at = (
            row.added_at.isoformat()
            if row.added_at is not None
            else (batch_info["added_at"] if batch_info is not None else None)
        )
        provenance[row.scenario_key] = ScenarioBatchProvenance(
            batch=batch_info,
            provenance_source=source,
            added_by=added_by,
            added_at=added_at,
        )
    return provenance


def batch_groups_by_scenario(
    *,
    environment: HostedHarnessJob,
    scenario_keys: Iterable[str],
) -> dict[str, tuple[str, str]]:
    """Map each scenario key to ``(batch_group_key, display_label)`` for ``group_by=batch`` totals."""
    wanted = list(dict.fromkeys(str(key) for key in scenario_keys if key))
    if not wanted:
        return {}

    rows = (
        HostedHarnessScenario.no_workspace_objects.filter(
            job=environment,
            scenario_key__in=wanted,
        )
        .select_related("batch")
        .only("scenario_key", "batch__id", "batch__label", "batch__source")
    )
    return {
        row.scenario_key: (
            (str(row.batch_id), batch_display_label(row.batch))
            if row.batch_id
            else (UNBATCHED_GROUP_KEY, UNBATCHED_GROUP_LABEL)
        )
        for row in rows
    }
