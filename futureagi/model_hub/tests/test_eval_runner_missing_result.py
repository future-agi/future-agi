"""A dataset eval row that cannot be scored is stored as an errored cell.

Drives the real per-row dataset evaluation (EvaluationRunner.
run_evaluation_for_row, which calls _process_eval_result). Only the evaluator
instance is replaced, so no provider call is made. Synthetic data only.
"""

import json
from types import SimpleNamespace

import pytest

from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    OwnerChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.views import eval_runner as eval_runner_module
from model_hub.views.eval_runner import EvaluationRunner

pytestmark = pytest.mark.django_db

# Literal reasons: these are the texts users see in the cell.
NO_RESULT_REASON = "The evaluator returned no result."
NO_MAPPING_REASON = (
    "The evaluation has no input mapping. Map its inputs and run it again."
)


class StubEvaluator:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    def run(self, **kwargs):
        self.calls += 1
        return self.result


@pytest.fixture
def run_row(organization, user, workspace, monkeypatch):
    """Returns run(evaluator, mapping) -> the stored eval cell."""
    # No usage metering: take the runner's own branch for installs without it.
    monkeypatch.setattr(eval_runner_module, "log_and_deduct_cost_for_api_request", None)
    monkeypatch.setattr(eval_runner_module, "refund_cost_for_api_call", None)
    # close_old_connections would drop the test transaction's connection.
    monkeypatch.setattr(eval_runner_module, "close_old_connections", lambda: None)
    # Few-shot retrieval closes every Django connection; a new eval has none.
    monkeypatch.setattr(
        EvaluationRunner, "get_few_shot_examples", lambda self, *a, **kw: []
    )

    dataset = Dataset.objects.create(
        name="missing-result-dataset",
        organization=organization,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        column_order=[],
        column_config={},
        workspace=workspace,
    )
    input_column = Column.objects.create(
        dataset=dataset,
        name="response",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(
        dataset=dataset,
        row=row,
        column=input_column,
        value="Synthetic answer: the capital of France is Paris.",
        status=CellStatus.PASS.value,
    )
    template = EvalTemplate.objects.create(
        name="missing-result-judge",
        description="Synthetic judge template",
        owner=OwnerChoices.USER.value,
        organization=organization,
        workspace=workspace,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "custom_eval": True,
            "required_keys": ["response"],
            "optional_keys": [],
            "output": "Pass/Fail",
            "rule_prompt": "Is this response polite? {{response}}",
        },
        choices=[],
        model="turing_large",
    )

    def run(evaluator, mapping="default"):
        if mapping == "default":
            mapping = {"response": str(input_column.id)}
        metric = UserEvalMetric.objects.create(
            name="missing-result-eval",
            dataset=dataset,
            template=template,
            user=user,
            workspace=workspace,
            organization=organization,
            model="turing_large",
            config={"mapping": mapping, "config": {}},
        )
        eval_column = Column.objects.create(
            dataset=dataset,
            name=metric.name,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        monkeypatch.setattr(
            EvaluationRunner, "_create_eval_instance", lambda self, **kw: evaluator
        )
        EvaluationRunner(
            user_eval_metric_id=metric.id,
            is_only_eval=True,
            source="dataset_evaluation",
            source_id=template.id,
            source_configs={"dataset_id": str(dataset.id), "source": "dataset"},
        ).run_evaluation_for_row(row.id)
        return Cell.objects.get(column=eval_column, row=row, deleted=False)

    return run


def test_evaluator_returning_none_stores_an_errored_cell(run_row):
    evaluator = StubEvaluator(None)

    cell = run_row(evaluator)

    assert evaluator.calls == 1
    assert cell.status == CellStatus.ERROR.value
    assert json.loads(cell.value_infos)["reason"] == NO_RESULT_REASON


def test_eval_without_a_mapping_stores_an_errored_cell(run_row):
    evaluator = StubEvaluator(None)

    cell = run_row(evaluator, mapping=None)

    assert evaluator.calls == 0
    assert cell.status == CellStatus.ERROR.value
    assert json.loads(cell.value_infos)["reason"] == NO_MAPPING_REASON


def test_evaluator_result_is_stored_as_before(run_row):
    result = {"data": "Passed", "failure": False, "reason": "Synthetic reason."}
    evaluator = StubEvaluator(SimpleNamespace(eval_results=[result]))

    cell = run_row(evaluator)

    assert evaluator.calls == 1
    assert cell.status == CellStatus.PASS.value
    assert cell.value == "Passed"
    assert json.loads(cell.value_infos)["reason"] == "Synthetic reason."
