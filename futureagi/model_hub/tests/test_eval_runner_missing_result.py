"""A dataset eval row that cannot be scored is stored as an errored cell.

Drives the real per-row dataset evaluation (EvaluationRunner.
run_evaluation_for_row, which calls _process_eval_result). The evaluator
instance is replaced, so no provider call is made. The metered tests also
replace the usage entry points the runner calls (API-call logging, refund and
the usage emit) with recorders that keep the API-call row in the database.
Synthetic data only.
"""

import json
from types import SimpleNamespace

import pytest

from agentic_eval.core_evals.fi_utils.evals_result import BatchRunResult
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
from tfc.constants.api_calls import APICallStatusChoices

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

    def run(evaluator, mapping="default", reason_column=False):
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
            config={"mapping": mapping, "config": {}, "reason_column": reason_column},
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


@pytest.fixture
def metering(run_row, monkeypatch):
    """Records the run's API-call row, its refunds and its usage events.

    Replaces only the metering entry points the runner imports, so the
    runner's own status and refund handling runs unchanged.
    """
    from ee.usage.models.usage import APICallLog

    recorded = SimpleNamespace(logs=[], refunds=[], usage=[])

    def log_api_call(
        organization, api_call_type, *, config, source, source_id, workspace
    ):
        log = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.PROCESSING.value,
            cost=0,
            config=json.dumps(config, default=str),
            source=source,
            source_id=str(source_id),
        )
        recorded.logs.append(log)
        return log

    def refund(api_call_log_row, config=None):
        recorded.refunds.append(api_call_log_row.id)

    def emit_usage(self, eval_instance, api_call_log_row, row):
        recorded.usage.append(api_call_log_row.id if api_call_log_row else None)

    monkeypatch.setattr(
        eval_runner_module, "log_and_deduct_cost_for_api_request", log_api_call
    )
    monkeypatch.setattr(eval_runner_module, "refund_cost_for_api_call", refund)
    monkeypatch.setattr(EvaluationRunner, "_emit_cell_usage", emit_usage)
    return recorded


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


NO_RESULT_BATCHES = [
    pytest.param(BatchRunResult(eval_results=[None]), id="none-in-batch"),
    pytest.param(BatchRunResult(eval_results=[]), id="empty-batch"),
    pytest.param(BatchRunResult(eval_results=None), id="batch-without-results"),
]


@pytest.mark.parametrize("result", NO_RESULT_BATCHES)
def test_batch_without_a_result_stores_an_errored_cell(run_row, result):
    # Evaluators wrap their result; one that could not run (for example
    # CustomPromptEvaluator without a judge client) leaves None in the batch.
    evaluator = StubEvaluator(result)

    cell = run_row(evaluator)

    assert evaluator.calls == 1
    assert cell.status == CellStatus.ERROR.value
    assert json.loads(cell.value_infos)["reason"] == NO_RESULT_REASON


@pytest.mark.parametrize(
    "result",
    [
        *NO_RESULT_BATCHES,
        pytest.param(None, id="none"),
    ],
)
@pytest.mark.requires_ee
def test_no_result_errors_the_cell_and_refunds_the_api_call(run_row, metering, result):
    evaluator = StubEvaluator(result)

    cell = run_row(evaluator)

    assert evaluator.calls == 1
    assert cell.status == CellStatus.ERROR.value
    assert json.loads(cell.value_infos)["reason"] == NO_RESULT_REASON
    [log] = metering.logs
    log.refresh_from_db()
    assert log.status == APICallStatusChoices.ERROR.value
    assert metering.refunds == [log.id]
    assert metering.usage == []


@pytest.mark.requires_ee
def test_scored_result_marks_the_api_call_successful(run_row, metering):
    result = {"data": "Passed", "failure": False, "reason": "Synthetic reason."}
    evaluator = StubEvaluator(BatchRunResult(eval_results=[result]))

    cell = run_row(evaluator)

    assert cell.status == CellStatus.PASS.value
    assert cell.value == "Passed"
    [log] = metering.logs
    log.refresh_from_db()
    assert log.status == APICallStatusChoices.SUCCESS.value
    assert metering.refunds == []
    assert metering.usage == [log.id]


@pytest.mark.requires_ee
def test_a_row_refused_for_two_models_emits_no_usage_event(
    organization, user, workspace, monkeypatch
):
    """The binding's column names a Jev model, its run setting an ordinary one,
    and the evaluator picks a model: the real build refuses it. The row is
    stored as an error with nothing deducted, and no usage event goes out."""
    from unittest.mock import patch

    from ee.usage.models.usage import APICallLog
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_api_request

    monkeypatch.setattr(
        eval_runner_module,
        "log_and_deduct_cost_for_api_request",
        log_and_deduct_cost_for_api_request,
    )
    monkeypatch.setattr(eval_runner_module, "close_old_connections", lambda: None)
    monkeypatch.setattr(
        EvaluationRunner, "get_few_shot_examples", lambda self, *a, **kw: []
    )
    dataset = Dataset.objects.create(
        name="refused-dataset",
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
        value="Synthetic answer.",
        status=CellStatus.PASS.value,
    )
    template = EvalTemplate.objects.create(
        name="refused-judge",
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
    )
    metric = UserEvalMetric.objects.create(
        name="refused-eval",
        dataset=dataset,
        template=template,
        user=user,
        workspace=workspace,
        organization=organization,
        model="jev-latest",
        config={
            "mapping": {"response": str(input_column.id)},
            "config": {},
            "run_config": {"model": "gpt-4o"},
        },
    )
    eval_column = Column.objects.create(
        dataset=dataset,
        name=metric.name,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
    )
    with (
        patch("tfc.ee_gates._jev_denied_off_cloud", return_value=False),
        patch("httpx.post") as post,
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        EvaluationRunner(
            user_eval_metric_id=metric.id,
            is_only_eval=True,
            source="dataset_evaluation",
            source_id=template.id,
            source_configs={"dataset_id": str(dataset.id), "source": "dataset"},
        ).run_evaluation_for_row(row.id)
    post.assert_not_called()
    emit.assert_not_called()
    cell = Cell.objects.get(column=eval_column, row=row, deleted=False)
    assert cell.status == CellStatus.ERROR.value
    [log] = APICallLog.objects.filter(source="dataset_evaluation")
    assert log.status == APICallStatusChoices.ERROR.value
    assert float(log.deducted_cost) == 0


class RefusingEvaluator:
    """Refuses as the agent evaluator does when the input alone is too large."""

    def __init__(self):
        self.calls = 0

    def run(self, **kwargs):
        from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

        self.calls += 1
        raise InputTooLargeNotSent()


@pytest.mark.requires_ee
def test_an_input_too_large_to_grade_is_not_charged(run_row, metering):
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    evaluator = RefusingEvaluator()

    cell = run_row(evaluator)

    assert evaluator.calls == 1
    assert cell.status == CellStatus.ERROR.value
    # The cell says why, not "try again".
    assert json.loads(cell.value_infos)["reason"] == str(InputTooLargeNotSent())
    [log] = metering.logs
    log.refresh_from_db()
    assert log.status == APICallStatusChoices.ERROR.value
    assert log.deducted_cost == 0
    assert metering.usage == []


@pytest.mark.requires_ee
def test_a_refusal_shows_its_own_reason_and_logs_a_warning(run_row, metering):
    from structlog.testing import capture_logs

    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    with capture_logs() as logs:
        cell = run_row(RefusingEvaluator(), reason_column=True)

    reason_cell = Cell.objects.get(
        column__name="missing-result-eval-reason", row=cell.row, deleted=False
    )
    assert reason_cell.status == CellStatus.ERROR.value
    assert reason_cell.value == str(InputTooLargeNotSent())
    assert "rerun" not in reason_cell.value.lower()
    row_errors = [e for e in logs if "evaluation of row" in e["event"]]
    assert [(e["log_level"], e.get("error_code")) for e in row_errors] == [
        ("warning", "input_too_large_not_sent")
    ]
