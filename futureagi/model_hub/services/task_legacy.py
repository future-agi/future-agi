"""Experiments that predate runs, read as side-by-side lanes.

A legacy experiment has no ``ExperimentRun``: its answers are the output cells
of each variant's experiment columns on the dataset's legacy rows, the same
cells the original results view reads. An experiment created with a snapshot
keeps them on its copied rows instead, read through the binding captured with
the copy. One lane stands for one experiment and each variant is one trial of
it.
"""

from uuid import UUID

from django.db.models import F, IntegerField, Value
from django.db.models.functions import Cast, Coalesce

from model_hub.models.choices import CellStatus, SourceChoices
from model_hub.models.develop_dataset import Cell
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.services.results_catalog import ResultsReadError

LEGACY_PREFIX = "legacy:"


def is_legacy(lane_id):
    return lane_id.startswith(LEGACY_PREFIX)


def legacy_experiment_id(lane_id):
    try:
        return UUID(lane_id[len(LEGACY_PREFIX) :])
    except ValueError:
        return None


def legacy_experiment(dataset, lane_id):
    """The live experiment of this dataset a lane names, or a read error."""
    experiment_id = legacy_experiment_id(lane_id)
    experiment = (
        ExperimentsTable.no_workspace_objects.filter(
            pk=experiment_id, dataset=dataset, deleted=False
        ).first()
        if experiment_id
        else None
    )
    if experiment is None:
        raise ResultsReadError("Experiment not found on this dataset", 404)
    if ExperimentRun.no_workspace_objects.filter(
        experiment=experiment, deleted=False
    ).exists():
        raise ResultsReadError(
            "This experiment has runs; compare its runs instead", 400
        )
    return experiment


def variants(experiment):
    """Live variants in the order the original results view lists them."""
    return list(
        experiment.experiment_datasets.filter(deleted=False)
        .annotate(
            config_order=Coalesce(
                F("prompt_config__order"),
                F("agent_config__order"),
                Cast(F("legacy_prompt_config__order"), IntegerField()),
                Value(999),
            )
        )
        .order_by("config_order", "created_at", "id")
    )


def legacy_row_id(dataset, row_id):
    from model_hub.models.dataset_versions import DatasetVersionItem

    return (
        DatasetVersionItem.no_workspace_objects.filter(
            dataset_version__dataset=dataset,
            dataset_version__deleted=False,
            dataset_version__organization_id=dataset.organization_id,
            dataset_version__workspace_id=dataset.workspace_id,
            example_id=row_id,
            deleted=False,
            legacy_row__isnull=False,
        )
        .values_list("legacy_row_id", flat=True)
        .first()
    )


def snapshot_row_id(dataset, snapshot, row_id):
    """The copied row this experiment ran for a compare example, or None.

    Only the bindings captured with the copy name it: the one for this example
    id, else the one for the single source row the example id names. When the
    example's own binding exists but its copy is unavailable, nothing is read.
    The copy must be a live row of a snapshot in the dataset's own tenant.
    """
    from model_hub.models.dataset_versions import DatasetVersionItem

    links = snapshot.examples.filter(
        snapshot_row__dataset_id=snapshot.snapshot_dataset_id
    )
    own = links.filter(version_item__example_id=row_id)
    if not own.exists():
        sources = set(
            DatasetVersionItem.no_workspace_objects.filter(
                dataset_version__dataset=dataset,
                dataset_version__deleted=False,
                dataset_version__organization_id=dataset.organization_id,
                dataset_version__workspace_id=dataset.workspace_id,
                example_id=row_id,
                deleted=False,
                legacy_row__isnull=False,
            ).values_list("legacy_row_id", flat=True)
        )
        if len(sources) != 1:
            return None
        own = links.filter(source_row_id=sources.pop())
    return (
        own.filter(
            snapshot_row__deleted=False,
            snapshot__snapshot_dataset__deleted=False,
            snapshot__snapshot_dataset__organization_id=dataset.organization_id,
            snapshot__snapshot_dataset__workspace_id=dataset.workspace_id,
            snapshot__dataset_version__dataset=dataset,
        )
        .values_list("snapshot_row_id", flat=True)
        .first()
    )


def trial_for(number, cells):
    from model_hub.services.task_comparison import text

    errored = [c for c in cells if c.status == CellStatus.ERROR.value]
    if len(cells) == 1:
        output = cells[0].value
    else:
        output = {c.column.name: c.value for c in cells}
    usage = [
        c.prompt_tokens + c.completion_tokens
        for c in cells
        if c.prompt_tokens is not None and c.completion_tokens is not None
    ]
    times = [c.response_time for c in cells if c.response_time is not None]
    error = errored[0].value if errored else None
    return {
        "trial": number,
        "outcome": "error" if errored else "unknown",
        "trace_id": None,
        "cost_usd": None,
        "wall_ms": sum(times) if times else None,
        "tokens": sum(usage) if usage else None,
        "final_answer": (text(output) if output is not None and not errored else None),
        "output": None if errored else output,
        "error": error,
        "scores": {},
        "checks": [],
        "steps": [],
        "story": [],
        "tool_calls": 0,
        "tool_errors": 0,
        "no_trace_reason": "No trace was recorded",
    }


def legacy_lane(dataset, row_id, rid, index, picked):
    from model_hub.models.native_experiment_runs import NativeExperimentSnapshot

    experiment = legacy_experiment(dataset, rid)
    snapshot = (
        NativeExperimentSnapshot.objects.filter(
            experiment=experiment,
            snapshot_dataset_id=experiment.snapshot_dataset_id,
        ).first()
        if experiment.snapshot_dataset_id
        else None
    )
    if snapshot is None:
        row, scope = legacy_row_id(dataset, row_id), {}
    else:
        row = snapshot_row_id(dataset, snapshot, row_id)
        scope = {"dataset_id": snapshot.snapshot_dataset_id}
    trials = []
    for variant in variants(experiment) if row else []:
        columns = list(
            variant.columns.filter(
                deleted=False, source=SourceChoices.EXPERIMENT.value, **scope
            ).order_by("created_at", "id")
        )
        cells = {
            c.column_id: c
            for c in Cell.no_workspace_objects.filter(
                row_id=row,
                column__in=columns,
                deleted=False,
                row__deleted=False,
                **scope,
            ).select_related("column")
        }
        found = [cells[c.id] for c in columns if c.id in cells]
        if found:
            trials.append(trial_for(len(trials) + 1, found))
    numbers = [t["trial"] for t in trials]
    if picked is not None and picked not in numbers:
        raise ResultsReadError("Trial not found on this row", 400)
    return {
        "run_id": rid,
        "label": "Legacy",
        "name": experiment.name,
        "kind": "prompt",
        "color_index": index,
        "experiment_id": str(experiment.id),
        "experiment_name": experiment.name,
        "sibling_run_ids": [rid],
        "dataset_version": None,
        "ran_row": bool(trials),
        "not_run_reason": None if trials else "Experiment did not include this row",
        "selected_trial": picked or (numbers[0] if numbers else 1),
        "trials": trials,
    }


def example_row_id(dataset, row_id):
    """The example id a row link names.

    The dataset table lists its rows by their own id; a link built from it
    names that id, while results are read by example id. An example id stays
    as it is, a table row id of this dataset becomes its example's id, and
    anything else is left for the caller's not-found.
    """
    from model_hub.models.dataset_versions import DatasetVersionItem

    items = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version__dataset=dataset,
        dataset_version__deleted=False,
        dataset_version__organization_id=dataset.organization_id,
        dataset_version__workspace_id=dataset.workspace_id,
        deleted=False,
    )
    if items.filter(example_id=row_id).exists():
        return row_id
    found = (
        items.filter(legacy_row_id=row_id)
        .order_by("-created_at", "id")
        .values_list("example_id", flat=True)
        .first()
    )
    return str(found) if found else row_id
