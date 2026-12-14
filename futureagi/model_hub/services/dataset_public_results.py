"""Public allow-list projection of stored results, one visible run per trial."""

import json
from math import isfinite

from django.db.models import Q

from model_hub.models.develop_dataset import Cell, Column
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.services.dataset_quick_tests import QUICK_TEST_KIND, without_quick_tests
from model_hub.services.persisted_run_comparison import _bindings
from model_hub.services.results_grid import assessed_scores, mean


def _evaluation(key, name, value, passed=None, status="assessed"):
    numeric = type(value) in (bool, int, float) and isfinite(value)
    value = value if numeric and status == "assessed" else None
    passed = passed if value is not None else None
    display = (
        ("Pass" if passed else "Fail")
        if passed is not None
        else (f"{value:g}" if value is not None else status.replace("_", " "))
    )
    return {
        "key": key,
        "name": name,
        "value": value,
        "passed": passed,
        "status": status,
        "display": display,
    }


def _append(runs, results, run_id, name, entries, total, suffix=""):
    metrics = {}
    for row_id, output, evals in entries:
        results.setdefault(row_id, []).append(
            {
                "run_id": run_id,
                "output": output,
                "evals": evals,
            }
        )
        for evaluation in evals:
            metrics.setdefault(evaluation["key"], []).append(evaluation)
    runs.append(
        {
            "run_id": run_id,
            "label": f"Run {len(runs) + 1}{suffix}",
            "name": name,
            "total": total,
            "scored": sum(
                any(e["value"] is not None for e in es) for _, _, es in entries
            ),
            "metrics": [
                {
                    "key": key,
                    "name": values[0]["name"],
                    "avg": mean([e["value"] for e in values]),
                    "pass_rate": mean([e["passed"] for e in values]),
                }
                for key, values in metrics.items()
            ],
        }
    )


def project_experiments(dataset, version, items):
    runs, results = [], {}
    row_ids = {str(item.example_id) for item in items}
    # A quick test (Try on one row) runs on a hidden host experiment: neither
    # the host nor its run is ever public. Both stored markers are read here,
    # at request time, so quick tests made before this check stay hidden too.
    native = (
        without_quick_tests(
            ExperimentRun.no_workspace_objects.filter(
                Q(experiment__isnull=True)
                | Q(
                    experiment__dataset=dataset,
                    experiment__deleted=False,
                ),
                dataset_version=version,
                deleted=False,
            ),
            prefix="experiment__",
        )
        .filter(Q(metadata__kind__isnull=True) | ~Q(metadata__kind=QUICK_TEST_KIND))
        .select_related("experiment")
        .order_by("created_at", "pk")
    )
    # A linked run is not evidence that every legacy variant was replaced.
    represented_outputs = set(
        NativeRunBinding.objects.filter(
            run__in=native,
        ).values_list("snapshot__experiment_id", "variant_id", "output_column_id")
    )
    for run in native:
        bindings = _bindings(run)
        allowed_datasets = [dataset.pk]
        if run.experiment and run.experiment.snapshot_dataset_id:
            allowed_datasets.append(run.experiment.snapshot_dataset_id)
        names = dict(
            UserEvalMetric._base_manager.filter(
                id__in=bindings,
                organization_id=dataset.organization_id,
                dataset_id__in=allowed_datasets,
            ).values_list("id", "name")
        )
        names = {str(key): name for key, name in names.items()}
        trials = {}
        for entry in ExperimentRunItem.no_workspace_objects.filter(
            run=run,
            deleted=False,
            example_id__in=row_ids,
        ).order_by("trial_number", "example_id", "pk"):
            scores = assessed_scores(entry.score_refs, bindings)
            evals = [
                _evaluation(
                    key,
                    names.get(key, "Evaluation"),
                    score["value"],
                    score["passed"],
                    score["status"] if entry.status == "completed" else "not_assessed",
                )
                for key, score in scores.items()
            ]
            trials.setdefault(entry.trial_number, []).append(
                (str(entry.example_id), entry.output, evals)
            )
        for number, entries in (trials or {1: []}).items():
            multiple = len(trials) > 1 or number != 1
            key = f"{run.pk}:trial:{number}" if multiple else str(run.pk)
            name = run.experiment.name if run.experiment else "Run"
            _append(
                runs,
                results,
                key,
                name,
                entries,
                len(items),
                f" · Trial {number}" if multiple else "",
            )
    _legacy(dataset, version, items, represented_outputs, runs, results)
    return {"runs": runs, "results": results}


def _legacy(dataset, version, items, represented_outputs, runs, results):
    """Legacy variant outputs copied from exactly the published version.

    An experiment shows only through its snapshot's stored identity, which names
    the version whose inputs were checked against the copied rows. An experiment
    without one (written into the dataset itself, or captured from other rows)
    may hold outputs of edited or unpublished rows, so it is left out.
    """
    from model_hub.models.native_experiment_runs import NativeExampleBinding

    source_rows = {
        str(item.legacy_row_id): str(item.example_id)
        for item in items
        if item.legacy_row_id
    }
    experiments = without_quick_tests(
        ExperimentsTable.no_workspace_objects.filter(
            dataset=dataset,
            deleted=False,
            snapshot_dataset__isnull=False,
        )
    ).order_by("created_at", "pk")
    for experiment in experiments:
        target = experiment.snapshot_dataset_id
        # Only persisted identities may join a snapshot to source rows, never
        # order, and only a snapshot bound to the published version counts.
        mapping = {
            str(link.snapshot_row_id): source_rows[str(link.source_row_id)]
            for link in NativeExampleBinding.objects.filter(
                snapshot__experiment=experiment,
                snapshot__snapshot_dataset_id=target,
                snapshot__dataset_version=version,
                snapshot_row__dataset_id=target,
                source_row_id__in=source_rows,
            )
        }
        if not mapping:
            continue
        variants = (
            ExperimentDatasetTable.no_workspace_objects.filter(
                Q(experiment=experiment) | Q(experiments_datasets_created=experiment),
                deleted=False,
            )
            .distinct()
            .order_by("created_at", "pk")
        )
        for variant in variants:
            columns = Column.no_workspace_objects.filter(
                Q(experiments_dataset_column=variant)
                | Q(source_id=str(variant.pk))
                | Q(source_id__startswith=f"{variant.pk}-"),
                dataset_id=target,
                dataset__organization_id=dataset.organization_id,
                dataset__deleted=False,
                deleted=False,
            ).distinct()
            outputs = [c for c in columns if c.source == "experiment"]
            evaluations = [
                c
                for c in columns
                if c.source
                in {
                    "experiment_evaluation",
                    "experiment_evaluation_tags",
                }
            ]
            cells = {
                (str(c.row_id), c.column_id): c
                for c in Cell.no_workspace_objects.filter(
                    dataset_id=target,
                    column__in=columns,
                    row_id__in=mapping,
                    row__dataset_id=target,
                    row__deleted=False,
                    deleted=False,
                )
            }
            for output in outputs:
                if (experiment.pk, variant.pk, output.pk) in represented_outputs:
                    continue
                entries = []
                for row, example in mapping.items():
                    answer = cells.get((row, output.pk))
                    if answer is None:
                        continue
                    evals = []
                    for column in evaluations:
                        prefix = (column.source_id or "").split("-sourceid-", 1)[0]
                        if prefix not in {str(variant.pk), f"{variant.pk}-{output.pk}"}:
                            continue
                        cell = cells.get((row, column.pk))
                        try:
                            value = json.loads(cell.value) if cell else None
                        except (TypeError, ValueError):
                            value = None
                        assessed = cell is not None and cell.status == "pass"
                        evals.append(
                            _evaluation(
                                str(column.pk),
                                column.name,
                                value,
                                status="assessed" if assessed else "not_assessed",
                            )
                        )
                    entries.append((example, answer.value, evals))
                _append(
                    runs,
                    results,
                    f"legacy:{variant.pk}:{output.pk}",
                    f"{experiment.name} · {variant.name}",
                    entries,
                    len(items),
                )
