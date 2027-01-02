"""Record the demo experiment's finished results as a tracked ExperimentRun.

The onboarding seed creates the "Response Generation" demo experiment as a
legacy experiment: its outputs and eval scores live in dataset cells. Runs
catalogues and leaderboards read only ``ExperimentRun`` rows, so without this
the Demo-dataset ranks nothing.

The run is written through the same services an SDK-recorded (external) run
uses: ``create_dataset_version`` freezes the rows, ``create_experiment_run``
pins the plan, and ``ingest_external_run_results`` records each row's output,
cost, latency and tokens, then finalizes the run. The demo outputs already
exist, so no model is called. The run id is derived from the experiment id, so
seeding again returns the existing run instead of adding one.

An external run records scores only against a saved evaluator version, and
built-in evaluators have none. Their scores stay in the experiment's own columns,
and the run is recorded on the dataset without the experiment, whose page then
keeps showing those columns.
"""

import json
import uuid
from typing import Any

import structlog
from django.db import transaction

from model_hub.models.choices import OwnerChoices, SourceChoices
from model_hub.models.dataset_splits import DatasetSplit
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column
from model_hub.models.evals_metric import EvalTemplateVersion
from model_hub.models.experiments import ExperimentRun
from model_hub.services.dataset_splits import live_rows, memberships

logger = structlog.get_logger(__name__)

# Stable namespace for demo run ids (uuid5 of the experiment id).
DEMO_RUN_NAMESPACE = uuid.UUID("5b0e3c1e-6d43-4f5e-9a59-0c4f6f1d1642")
DEMO_RUN_NAME = "Response Generation · o1-mini"
SNAPSHOT_FORMAT = "dataset-rows-v1"
_BATCH = 100


def demo_run_id(experiment):
    return uuid.uuid5(DEMO_RUN_NAMESPACE, f"demo-experiment-run:{experiment.id}")


def _json(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _score(value):
    """Demo eval cells hold a float score or a Passed/Failed verdict."""
    text = str(value).strip() if value is not None else ""
    if text.lower() in {"passed", "pass", "true"}:
        return 1.0
    if text.lower() in {"failed", "fail", "false"}:
        return 0.0
    return _number(text)


def _ensure_evaluator_version(metric):
    """A run pins evaluator versions; give a version-less template its v1."""
    if EvalTemplateVersion.objects.resolve_for_metric(metric) is not None:
        return
    template = metric.template
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=template.config or {},
        criteria=template.criteria or "",
        model=template.model or "",
        organization=template.organization,
        workspace=template.workspace,
        make_default=True,
    )


def _snapshot_rows(dataset, columns):
    """Freeze live dataset rows in the canonical dataset-rows-v1 shape."""
    rows = list(live_rows(dataset).select_for_update().order_by("order", "id"))
    result = {
        str(row.id): {
            "values": {},
            "row_id": str(row.id),
            "order": row.order,
            "metadata": row.metadata or {},
            "split_ids": [],
            "created_at": row.created_at.isoformat(),
            "updated_at": row.updated_at.isoformat(),
        }
        for row in rows
    }
    if not result:
        return result
    for cell in (
        Cell.no_workspace_objects.select_for_update(of=("self",))
        .filter(
            row_id__in=result,
            row__dataset=dataset,
            column_id__in=columns,
            deleted=False,
        )
        .iterator(chunk_size=500)
    ):
        result[str(cell.row_id)]["values"][str(cell.column_id)] = cell.value
    for row_id, split_id in (
        memberships(dataset)
        .filter(row_id__in=result)
        .order_by("split_id")
        .values_list("row_id", "split_id")
    ):
        result[str(row_id)]["split_ids"].append(str(split_id))
    return result


def _dataset_version(dataset, user):
    """The rows the legacy experiment ran on, frozen as a dataset version."""
    from model_hub.services.dataset_schema import user_columns
    from model_hub.services.dataset_version_service import (
        DatasetVersionItemInput,
        create_dataset_version,
    )

    existing = (
        DatasetVersion.no_workspace_objects.filter(
            dataset=dataset,
            deleted=False,
            metadata__snapshot_format=SNAPSHOT_FORMAT,
            metadata__demo_seed=True,
        )
        .order_by("created_at", "id")
        .first()
    )
    if existing is not None:
        return existing
    columns = {
        str(column.id): column
        for column in user_columns(dataset)
        if column.source == SourceChoices.OTHERS.value
    }
    snapshots = _snapshot_rows(dataset, columns)
    order = {key: index for index, key in enumerate(dataset.column_order or [])}
    splits: list[Any] = [
        {"id": str(split.id), "name": split.name, "color": split.color}
        for split in DatasetSplit.objects.filter(dataset=dataset)
    ]
    return create_dataset_version(
        dataset=dataset,
        items=[
            DatasetVersionItemInput(
                input={"values": state.pop("values")},
                metadata=state,
                legacy_row_id=uuid.UUID(row_id),
            )
            for row_id, state in snapshots.items()
        ],
        created_by=user,
        description="Demo dataset rows",
        metadata={
            "environment": {},
            "snapshot_format": SNAPSHOT_FORMAT,
            "demo_seed": True,
            "columns": [
                {
                    "id": str(c.id),
                    "name": c.name,
                    "data_type": c.data_type,
                    "source": c.source,
                    "metadata": c.metadata or {},
                }
                for c in sorted(
                    columns.values(),
                    key=lambda c: (
                        order.get(str(c.id), len(order)),
                        c.created_at,
                        c.id,
                    ),
                )
            ],
            "splits": splits,
        },
    )


def _experiment_columns(experiment, metrics):
    """The legacy output column and one score column per demo evaluator."""
    exp_dataset = experiment.experiments_datasets.order_by("created_at", "id").first()
    if exp_dataset is None:
        raise ValueError("demo experiment has no variant")
    columns = list(
        Column.no_workspace_objects.filter(
            id__in=exp_dataset.columns.all(),
            deleted=False,
        )
    )
    output = next(
        (c for c in columns if c.source == SourceChoices.EXPERIMENT.value), None
    )
    if output is None:
        raise ValueError("demo experiment has no output column")
    scores = {}
    for metric in metrics:
        source_id = f"{exp_dataset.id}-sourceid-{metric.id}"
        column = next(
            (
                c
                for c in columns
                if c.source == SourceChoices.EXPERIMENT_EVALUATION.value
                and c.source_id == source_id
                and not c.name.endswith("-reason")
            ),
            None,
        )
        if column is not None:
            scores[str(metric.id)] = column
    return output, scores


def _result(example_id, output_cell, score_cells, pins):
    from model_hub.services.experiment_run_ingestion import ExternalRunResultInput

    infos = _json(output_cell.value_infos) if output_cell else {}
    raw_meta = infos.get("metadata")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    raw_cell_meta = meta.get("cell_metadata")
    cell_meta: dict[str, Any] = raw_cell_meta if isinstance(raw_cell_meta, dict) else {}
    raw_usage = cell_meta.get("usage")
    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    raw_cost = meta.get("cost")
    cost: dict[str, Any] = raw_cost if isinstance(raw_cost, dict) else {}
    token_usage: dict[str, Any] = {
        key: int(usage[key])
        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        if _number(usage.get(key)) is not None
    }
    refs = []
    for metric_id, pin in pins.items():
        cell = score_cells.get(metric_id)
        value = _score(cell.value) if cell is not None else None
        refs.append(
            {
                "metric_id": metric_id,
                "evaluator_version_id": pin,
                "status": "assessed" if value is not None else "not_assessed",
                "value": value,
            }
        )
    completed = output_cell is not None and output_cell.value not in (None, "")
    return ExternalRunResultInput(
        example_id=example_id,
        trial_number=1,
        receipt_key=f"demo-seed:{example_id}",
        status="completed" if completed else "skipped",
        output={"text": output_cell.value} if completed else None,
        latency_ms=_number(meta.get("response_time_ms")),
        token_usage=token_usage or None,
        cost=_number(cost.get("total_cost")),
        score_refs=refs,
    )


def seed_demo_experiment_run(experiment, user):
    """Create (once) the completed run for the demo experiment; return it."""
    from model_hub.services.experiment_run_creation import create_experiment_run
    from model_hub.services.experiment_run_ingestion import (
        ingest_external_run_results,
    )

    run_id = demo_run_id(experiment)
    existing = ExperimentRun.all_objects.filter(pk=run_id).first()
    if existing is not None and existing.completed_at is not None:
        return existing
    dataset = experiment.dataset
    evaluators = list(
        experiment.user_eval_template_ids.filter(deleted=False).select_related(
            "template"
        )
    )
    # Every organization shares a built-in evaluator: a version saved on it here
    # would change how it runs for all of them, so the run leaves it out.
    metrics = sorted(
        (m for m in evaluators if m.template.owner != OwnerChoices.SYSTEM.value),
        key=lambda m: str(m.id),
    )
    # With a run of its own, the experiment's page shows only that run's scores.
    # A run without every evaluator would hide some, so only the dataset gets it.
    run_experiment = experiment if len(metrics) == len(evaluators) else None
    with transaction.atomic():
        for metric in metrics:
            _ensure_evaluator_version(metric)
        version = (
            existing.dataset_version
            if existing is not None
            else _dataset_version(dataset, user)
        )
        examples = {
            str(item.legacy_row_id): item.example_id
            for item in DatasetVersionItem.no_workspace_objects.filter(
                dataset_version=version, deleted=False
            )
        }
        rows = list(
            live_rows(dataset).filter(id__in=list(examples)).order_by("order", "id")
        )
        run = create_experiment_run(
            run_id=run_id,
            dataset_version=version,
            created_by=user,
            task_kind="external",
            experiment=run_experiment,
            evaluator_metrics=metrics,
            expected_items=[(examples[str(row.id)], 1) for row in rows],
            model_config={"model": "o1-mini"},
            metadata={"name": DEMO_RUN_NAME, "source": "demo_seed"},
        )
        pins = {
            pin["metric_id"]: pin["evaluator_version_id"]
            for pin in run.evaluator_versions
        }
        output_column, score_columns = _experiment_columns(experiment, metrics)
        cells = {}
        for cell in Cell.no_workspace_objects.filter(
            dataset=dataset,
            row__in=rows,
            column_id__in=[output_column.id] + [c.id for c in score_columns.values()],
            deleted=False,
        ):
            cells[(str(cell.row_id), str(cell.column_id))] = cell
        results = [
            _result(
                examples[str(row.id)],
                cells.get((str(row.id), str(output_column.id))),
                {
                    metric_id: cells.get((str(row.id), str(column.id)))
                    for metric_id, column in score_columns.items()
                },
                pins,
            )
            for row in rows
        ]
        for start in range(0, len(results), _BATCH):
            ingest_external_run_results(
                run_id=run.id,
                organization_id=dataset.organization_id,
                workspace_id=dataset.workspace_id,
                results=results[start : start + _BATCH],
            )
    run = ExperimentRun.all_objects.get(pk=run_id)
    logger.info(
        "demo_experiment_run_seeded",
        experiment_id=str(experiment.id),
        run_id=str(run.id),
        status=run.status,
    )
    return run
