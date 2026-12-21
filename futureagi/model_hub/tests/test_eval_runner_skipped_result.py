"""Regression tests for skipped/N/A Pass/Fail function evaluations in EvaluationRunner."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    ModelTypes,
    OwnerChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.views.eval_runner import EvaluationRunner


def _make_runner_with_template(eval_type_id="CustomCodeEval"):
    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.eval_template = SimpleNamespace(
        config={"eval_type_id": eval_type_id, "output": "Pass/Fail"},
        choice_scores=None,
        multi_choice=False,
        choices=[],
    )
    runner.user_eval_metric = SimpleNamespace(config={})
    return runner


@pytest.mark.parametrize(
    "metadata",
    [
        json.dumps({"status": "skipped", "skipped": True}),
        {"status": "skipped"},
        {"status": "N/A"},
        {"skipped": True},
    ],
)
def test_format_output_with_row_honors_skipped_metadata_for_function_eval(metadata):
    runner = _make_runner_with_template()
    row = SimpleNamespace(id="row-1")
    response = {
        "output": "Pass/Fail",
        "data": {"output": ["step-1", "step-2"]},
        "failure": None,
        "metrics": [],
        "metadata": metadata,
        "reason": "Skipped (N/A): at least one bound must be configured",
    }

    formatted = runner.format_output(response, row=row)

    assert formatted == "N/A"
    assert formatted not in {"Passed", "Failed"}


def test_format_output_with_row_preserves_configured_pass_and_fail():
    runner = _make_runner_with_template()
    row = SimpleNamespace(id="row-1")

    passed = runner.format_output(
        {
            "output": "Pass/Fail",
            "data": {"output": ["step-1", "step-2"]},
            "failure": False,
            "metadata": None,
        },
        row=row,
    )
    failed = runner.format_output(
        {
            "output": "Pass/Fail",
            "data": {"output": ["step-1"]},
            "failure": True,
            "metadata": None,
        },
        row=row,
    )

    assert passed == "Passed"
    assert failed == "Failed"


class _SkippedFunctionEvaluator:
    """Simulates FunctionEvaluator returning a skipped/N/A result (e.g. unconfigured step_count)."""

    def run(self, **kwargs):
        return SimpleNamespace(
            eval_results=[
                {
                    "data": {"output": kwargs.get("output", ["step-1"])},
                    "reason": "Skipped (N/A): at least one of expected_steps, min_steps, or max_steps must be configured",
                    "runtime": 1,
                    "model": None,
                    "metadata": json.dumps({"status": "skipped", "skipped": True}),
                    "metrics": [],
                    "failure": None,
                    "datapoint_field_annotations": None,
                }
            ]
        )


@pytest.mark.django_db
def test_process_eval_result_writes_na_for_skipped_function_eval(
    organization, workspace, user
):
    dataset = Dataset.no_workspace_objects.create(
        name="step-count-skipped-dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        model_type=ModelTypes.GENERATIVE_LLM.value,
    )
    input_column = Column.objects.create(
        dataset=dataset,
        name="output",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(
        dataset=dataset,
        row=row,
        column=input_column,
        value="step 1, step 2",
        status=CellStatus.PASS.value,
    )
    template = EvalTemplate.objects.create(
        name="step-count-skipped-test",
        owner=OwnerChoices.SYSTEM.value,
        organization=organization,
        workspace=workspace,
        eval_type="code",
        config={
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["output"],
            "optional_keys": ["expected_steps", "min_steps", "max_steps"],
            "output": "Pass/Fail",
        },
        choices=[],
    )
    metric = UserEvalMetric.objects.create(
        name="step-count-col",
        dataset=dataset,
        template=template,
        user=user,
        workspace=workspace,
        organization=organization,
        model="custom",
        config={
            "mapping": {"output": str(input_column.id)},
            "config": {},
        },
    )
    eval_column = Column.objects.create(
        dataset=dataset,
        name=metric.name,
        data_type=DataTypeChoices.BOOLEAN.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
    )

    runner = EvaluationRunner(
        user_eval_metric_id=metric.id,
        is_only_eval=True,
        source="dataset_evaluation",
        source_id=template.id,
        source_configs={"dataset_id": str(dataset.id), "source": "dataset"},
    )
    runner.eval_template = runner._prepare_template(template)
    skipped_eval = _SkippedFunctionEvaluator()

    with (
        patch.object(runner, "_handle_api_call", return_value=None),
        patch.object(
            runner,
            "_run_evaluation",
            return_value=(
                skipped_eval.run(output="step 1, step 2"),
                None,
                None,
                None,
                skipped_eval,
                None,
            ),
        ),
        patch.object(runner, "_emit_cell_usage", return_value=None),
    ):
        response, status, value = runner._process_eval_result(
            row, metric.config["mapping"]
        )
        runner._create_cell(dataset, eval_column, row, response, value, status)

    assert value == "N/A"
    assert value not in {"Passed", "Failed"}
    assert response["failure"] is None
    assert json.loads(response["metadata"])["status"] == "skipped"

    cell = Cell.objects.get(column=eval_column, row=row, deleted=False)
    assert cell.value == "N/A"
    assert cell.value not in {"Passed", "Failed"}
    assert cell.value_infos is not None
    stored = json.loads(cell.value_infos)
    assert stored["failure"] is None
    assert json.loads(stored["metadata"])["status"] == "skipped"
