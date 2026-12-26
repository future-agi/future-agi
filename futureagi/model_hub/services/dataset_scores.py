"""Each dataset's baseline and best score, for the dataset list's filters.

A run's score is the mean of its assessed results on the dataset's main
evaluation, as the Experiments tab averages it (results_catalog.catalog_metrics).
The main evaluation is one of the pinned baseline's, else of the newest finished
run's: one with a pass/fail rule first, then by name, as in the Row view
(row_runs). Nothing is stored or scored again: the database averages the recorded
results of the runs that were asked for.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from uuid import UUID

from django.db import connections
from django.db.models import F, Q

from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import (
    DatasetBaseline,
    ExperimentRun,
    ExperimentRunItem,
)
from model_hub.services.dataset_runs import BASELINE_STATUSES
from model_hub.services.evaluator_comparison_identity import comparison_keys
from model_hub.services.experiment_run_read import result_summaries
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.services.persisted_run_comparison import _bindings
from model_hub.services.results_root_causes import (
    pass_rule_keys,
    pinned_metric_direction,
)

MAX_RUNS = 5_000
MAX_RESULTS = 500_000

# A deleted run item, a failed try and a try without a verdict count nowhere else
# in Results either.
_MEANS = """
SELECT item.run_id, ref ->> 'metric_id',
       AVG(CASE jsonb_typeof(score.value)
           WHEN 'number' THEN (score.value #>> '{}')::double precision
           WHEN 'boolean' THEN (score.value #>> '{}')::boolean::int
       END)
FROM model_hub_experimentrunitem item
CROSS JOIN LATERAL jsonb_array_elements(
    CASE jsonb_typeof(item.score_refs) WHEN 'array' THEN item.score_refs
         ELSE '[]'::jsonb END
) ref
CROSS JOIN LATERAL (
    SELECT COALESCE(ref -> 'value', ref -> 'score') AS value
) score
WHERE item.run_id = ANY(%s)
  AND NOT item.deleted
  AND item.status = 'completed'
  AND (item.error IS NULL OR item.error = 'null'::jsonb)
  AND ref ->> 'status' = 'assessed'
GROUP BY 1, 2
"""


class TooManyResults(ValueError):
    """More runs or results than one list request may average."""


@dataclass(frozen=True)
class DatasetScores:
    baseline: float | None = None
    best: float | None = None


def _not(path, value):
    """NULL-safe: a run without the key is not that value."""
    return Q(**{f"{path}__isnull": True}) | ~Q(**{path: value})


def _finished_runs(dataset_ids):
    """The finished runs the Experiments tab lists, newest first per dataset."""
    return (
        ExperimentRun.no_workspace_objects.filter(
            Q(experiment__isnull=True)
            | Q(
                experiment__deleted=False,
                experiment__dataset_id=F("dataset_version__dataset_id"),
            ),
            _not("metadata__kind", "quick_test"),
            _not("metadata__non_final", True),
            _not("metadata___futureagi_run_write__recording__recorded", False),
            dataset_version__dataset_id__in=dataset_ids,
            dataset_version__deleted=False,
            status__in=BASELINE_STATUSES,
        )
        .select_related("dataset_version")
        .only(
            "id",
            "task_kind",
            "evaluator_versions",
            "dataset_version__dataset_id",
        )
        .order_by(F("ordinal").desc(nulls_last=True), "-created_at", "-id")
    )


def _pins_of(run):
    """The run's evaluations by local id, or None when they cannot be read."""
    try:
        comparison_keys(run)
        return _bindings(run)
    except RunWriteError:
        return None


def _means(run_ids: Collection[UUID], using: str) -> dict[tuple[str, str], float]:
    with connections[using].cursor() as cursor:
        cursor.execute(_MEANS, [list(run_ids)])
        return {
            (str(run_id), metric): mean
            for run_id, metric, mean in cursor.fetchall()
            if mean is not None
        }


def dataset_scores(
    dataset_ids: Collection[UUID], *, best: bool
) -> dict[UUID, DatasetScores]:
    """The scores of the datasets that have one; ``best`` reads every run."""
    pinned = dict(
        DatasetBaseline.no_workspace_objects.filter(
            dataset_id__in=dataset_ids
        ).values_list("dataset_id", "run_id")
    )
    queryset = _finished_runs(dataset_ids)
    if not best:
        queryset = queryset.filter(pk__in=pinned.values())
    found = list(queryset[: MAX_RUNS + 1])
    if len(found) > MAX_RUNS:
        raise TooManyResults
    items = ExperimentRunItem.no_workspace_objects.filter(run__in=found)
    if items.count() > MAX_RESULTS:
        raise TooManyResults

    runs: dict[UUID, list[tuple[ExperimentRun, dict]]] = {}
    for run in found:
        pins = _pins_of(run)
        if pins is not None:
            runs.setdefault(run.dataset_version.dataset_id, []).append((run, pins))
    # The run whose evaluations name the main one: the baseline, else the newest.
    leading = {
        dataset_id: next(
            (entry for entry in entries if entry[0].id == pinned.get(dataset_id)),
            entries[0],
        )
        for dataset_id, entries in runs.items()
    }
    names = {
        str(pk): name or ""
        for pk, name in UserEvalMetric._base_manager.filter(
            pk__in={key for _, pins in leading.values() for key in pins}
        ).values_list("pk", "name")
    }
    means = _means([run.id for run in found], items.db) if found else {}
    # An uploaded run without evaluations has the pass rate of its own results.
    uploaded = result_summaries(
        [
            run.id
            for dataset_id, entries in runs.items()
            if not leading[dataset_id][1]
            for run, pins in entries
            if not pins and run.task_kind == ExperimentRun.TaskKind.EXTERNAL
        ]
    )

    scores = {}
    for dataset_id, entries in runs.items():
        lead, lead_pins = leading[dataset_id]
        values: dict[UUID, float] = {}
        higher = True
        if lead_pins:
            ruled = pass_rule_keys(lead_pins)
            main = min(
                lead_pins,
                key=lambda key: (key not in ruled, names.get(key, "").casefold(), key),
            )
            higher = pinned_metric_direction(lead_pins[main]) is not False
            shared = comparison_keys(lead)[main]
            for run, _pins in entries:
                for local, key in comparison_keys(run).items():
                    if key == shared and (str(run.id), local) in means:
                        values[run.id] = means[(str(run.id), local)]
        else:
            for run, _pins in entries:
                summary = uploaded.get(run.id)
                if summary and summary["total"]:
                    values[run.id] = summary["passed"] / summary["total"]
        scores[dataset_id] = DatasetScores(
            # Without a pinned run there is no baseline.
            baseline=values.get(pinned.get(dataset_id)),  # type: ignore[arg-type]
            best=(max if higher else min)(values.values()) if best and values else None,
        )
    return scores
