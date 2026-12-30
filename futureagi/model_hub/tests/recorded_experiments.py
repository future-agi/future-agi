"""Recorded prompt experiments for tests: real snapshots, runs, receipts and scores."""

from __future__ import annotations

import uuid
from concurrent.futures import Future
from dataclasses import dataclass, field

from django.db import connections

from model_hub.models.choices import CellStatus, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentRun,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import NativeExampleBinding
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.services.native_run_binding import bind_native_run
from model_hub.services.native_run_recording import (
    finish_native_run,
    mark_native_run,
    record_attempt,
    start_attempt,
)

EXACT_MATCH = """
def evaluate(output=None, expected=None, **kwargs):
    return {"score": 0.9 if output == expected else 0.2, "reason": "compared"}
"""


class InlineExecutor:
    """Run a row in the test's own thread, so it sees the test's transaction."""

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def submit(self, fn, *args, **kwargs):
        future: Future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001 - a Future carries any failure
            future.set_exception(exc)
        return future


def run_code_evals_locally(monkeypatch, settings) -> None:
    """Score with the real evaluator code, in the local sandbox and this thread."""
    from agentic_eval.core_evals.fi_utils import sandbox
    from agentic_eval.core_evals.fi_utils.tests._local_sandbox_harness import (
        patch_local_executor,
    )

    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "")
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
    settings.CLOUD_DEPLOYMENT = ""
    patch_local_executor(monkeypatch)
    monkeypatch.setattr(
        "model_hub.views.eval_runner.ThreadPoolExecutor", InlineExecutor
    )
    # The test's transaction lives on the one connection the runner would close.
    monkeypatch.setattr(connections, "all", lambda *args, **kwargs: [])


def make_dataset(organization, workspace, user, rows=(("q1", "a1"), ("q2", "a2"))):
    """A dataset with an ``input`` and an ``expected`` column."""
    dataset = Dataset.no_workspace_objects.create(
        name=f"recorded-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    columns = [
        Column.no_workspace_objects.create(
            dataset=dataset,
            name=name,
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
        for name in ("input", "expected")
    ]
    dataset.column_order = [str(column.id) for column in columns]
    dataset.save(update_fields=["column_order"])
    for values in rows:
        add_row(dataset, *values)
    return dataset


def add_row(dataset, *values):
    row = Row.no_workspace_objects.create(
        dataset=dataset,
        order=Row.no_workspace_objects.filter(dataset=dataset).count(),
    )
    columns = Column.no_workspace_objects.filter(
        id__in=dataset.column_order, dataset=dataset
    )
    by_id = {str(column.id): column for column in columns}
    for column_id, value in zip(dataset.column_order, values, strict=False):
        Cell.no_workspace_objects.create(
            dataset=dataset, column=by_id[column_id], row=row, value=value
        )
    return row


def make_code_eval(organization, workspace, code=EXACT_MATCH, **fields):
    """A code evaluator with its first version."""
    config = {"eval_type_id": "CustomCodeEval", "code": code, "custom_eval": True}
    template = EvalTemplate.no_workspace_objects.create(
        **{
            "name": f"code-{uuid.uuid4().hex[:8]}",
            "owner": "user",
            "eval_type": "code",
            "organization": organization,
            "workspace": workspace,
            "output_type_normalized": "percentage",
            "config": config,
            **fields,
        }
    )
    add_version(template, code, default=True)
    return template


def add_version(template, code, *, default=False):
    return EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={**template.config, "code": code},
        organization=template.organization,
        workspace=template.workspace,
        make_default=default,
    )


@dataclass
class RecordedExperiment:
    dataset: Dataset
    experiment: ExperimentsTable
    snapshot: Dataset
    variant: ExperimentDatasetTable
    output: Column
    user: object
    columns: dict = field(default_factory=dict)

    def attach_eval(self, template, *, name="Expected match", **fields):
        """This experiment's own copy of an evaluator, mapped to its own columns."""
        metric = UserEvalMetric.no_workspace_objects.create(
            **{
                "name": name,
                "template": template,
                "dataset": self.snapshot,
                "source_id": str(self.experiment.id),
                "user": self.user,
                "organization": self.dataset.organization,
                "workspace": self.dataset.workspace,
                "status": StatusType.EXPERIMENT_EVALUATION.value,
                "config": {
                    "mapping": {
                        "output": "output",
                        "expected": str(self.columns["expected"].id),
                    },
                    "reason_column": True,
                },
                **fields,
            }
        )
        self.experiment.user_eval_template_ids.add(metric)
        return metric

    def record_run(self, outputs, scores=None) -> ExperimentRun:
        """A finished run: every row has a sealed receipt and its output cell."""
        run = bind_native_run(
            dataset=self.dataset,
            experiment=self.experiment,
            variant=self.variant,
            output_column=self.output,
            created_by=self.user,
            execution_id=uuid.uuid4(),
            effective_settings={"trials": 1, "concurrency": 1},
        )
        mark_native_run(dataset=self.dataset, run_id=run.id, status="queued")
        links = NativeExampleBinding.objects.filter(
            snapshot__experiment=self.experiment
        ).order_by("row_order", "id")
        for index, (link, output) in enumerate(zip(links, outputs, strict=True)):
            attempt = {
                "dataset": self.dataset,
                "run_id": run.id,
                "snapshot_row_id": link.snapshot_row_id,
                "attempt_key": f"attempt-{index}",
            }
            start_attempt(**attempt)
            record_attempt(
                **attempt,
                status="completed",
                output=output,
                score_refs=[
                    {
                        "metric_id": pin["metric_id"],
                        "evaluator_version_id": pin["evaluator_version_id"],
                        "status": "assessed",
                        "value": scores[index],
                    }
                    for pin in run.evaluator_versions
                ],
            )
            Cell.no_workspace_objects.update_or_create(
                dataset=self.snapshot,
                column=self.output,
                row_id=link.snapshot_row_id,
                defaults={"value": output, "status": CellStatus.PASS.value},
            )
        finish_native_run(dataset=self.dataset, run_id=run.id)
        run.refresh_from_db()
        assert run.status == ExperimentRun.Status.COMPLETED
        return run


def make_experiment(dataset, user, prompt_version, *, name="Experiment"):
    """An experiment on its own snapshot of the dataset, with one prompt variant."""
    experiment = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset,
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        user=user,
        status=StatusType.COMPLETED.value,
    )
    snapshot, columns, _rows = create_dataset_snapshot(
        dataset, experiment, native_identity=True
    )
    variant = ExperimentDatasetTable.no_workspace_objects.create(
        name=name, experiment=experiment
    )
    ExperimentPromptConfig.no_workspace_objects.create(
        experiment_dataset=variant,
        prompt_version=prompt_version,
        prompt_template=prompt_version.original_template,
        name=name,
        model="model-a",
        model_params={"temperature": 0.2},
    )
    output = Column.no_workspace_objects.create(
        dataset=snapshot,
        name=f"{name}-output",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
        source_id=str(variant.id),
    )
    variant.columns.add(output)
    experiment.refresh_from_db()
    return RecordedExperiment(
        dataset=dataset,
        experiment=experiment,
        snapshot=snapshot,
        variant=variant,
        output=output,
        user=user,
        columns={column.name: column for column in columns.values()},
    )
