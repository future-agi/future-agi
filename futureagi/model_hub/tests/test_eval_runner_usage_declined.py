"""A dataset eval row the usage limiter declines is never evaluated.

Drives the real per-row evaluation (EvaluationRunner.run_evaluation_for_row),
the real full run and batch runs (EvaluationRunner.run_prompt) and the real
rerun of selected rows (run_evaluation_task). The usage entry point answers
with the limiter's rate_limited API call row; the evaluator instance, the
refund and the usage emit are replaced with recorders, so the tests can assert
no model call and no charge is made. The run tests drive the real thread
pools, so they use a transactional database. Synthetic data only.
"""

import json
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from structlog.testing import capture_logs

from agentic_eval.core_evals.fi_utils.exceptions import (
    EvalConfigError,
    MissingRequiredInputError,
)
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.views import eval_runner as eval_runner_module
from model_hub.views.develop_dataset import run_evaluation_task
from model_hub.views.eval_runner import EvaluationRunner
from tfc.constants.api_calls import APICallStatusChoices
from tfc.tests import usage_refusal_fixtures
from tfc.utils.error_codes import get_error_for_api_status

usage_refusals = usage_refusal_fixtures.usage_refusals

# Literal text: this is what users see in the cell.
PLAN_MESSAGE = "Rate limit reached. Please try again later or upgrade your plan."
DECLINED = APICallStatusChoices.RATE_LIMITED.value
NO_CREDITS = APICallStatusChoices.INSUFFICIENT_CREDITS.value
OTHER_STATUSES = [
    status
    for status in APICallStatusChoices.values
    if status not in (DECLINED, APICallStatusChoices.PROCESSING.value)
]


class StubEvaluator:
    """Stands in for the model-backed evaluator and counts its runs."""

    def __init__(self):
        self.calls = 0

    def run(self, **kwargs):
        self.calls += 1
        return SimpleNamespace(
            eval_results=[
                {"data": "Passed", "failure": False, "reason": "Synthetic reason."}
            ]
        )


@pytest.fixture
def eval_run(organization, user, workspace):
    """A dataset eval over two rows, with its eval column."""
    dataset = Dataset.objects.create(
        name="usage-declined-dataset",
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
    rows = [Row.objects.create(dataset=dataset, order=index) for index in range(2)]
    for row in rows:
        Cell.objects.create(
            dataset=dataset,
            row=row,
            column=input_column,
            value="Synthetic answer: the capital of France is Paris.",
            status=CellStatus.PASS.value,
        )
    template = EvalTemplate.objects.create(
        name="usage-declined-judge",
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
    metric = UserEvalMetric.objects.create(
        name="usage-declined-eval",
        dataset=dataset,
        template=template,
        user=user,
        workspace=workspace,
        organization=organization,
        model="turing_large",
        config={
            "mapping": {"response": str(input_column.id)},
            "config": {},
            "reason_column": False,
        },
    )
    eval_column = Column.objects.create(
        dataset=dataset,
        name=metric.name,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
    )
    return SimpleNamespace(
        dataset=dataset,
        rows=rows,
        template=template,
        metric=metric,
        eval_column=eval_column,
    )


@pytest.fixture
def limiter(monkeypatch):
    """The usage entry point answers with one API call row per call, its
    status taken in order from ``statuses``, then ``status`` once the list is
    empty (the limiter's rate_limited row by default). Records the
    evaluator's runs, refunds and usage events."""
    recorded = SimpleNamespace(
        status=DECLINED,
        statuses=[],
        logs=[],
        refunds=[],
        usage=[],
        evaluator=StubEvaluator(),
    )

    def log_api_call(*args, **kwargs):
        status = recorded.statuses.pop(0) if recorded.statuses else recorded.status
        # A real API call row stores its config as a JSON string, which a
        # scored row reads back and extends.
        log = MagicMock(status=status, config=json.dumps({}))
        recorded.logs.append(log)
        return log

    def refund(api_call_log_row, config=None):
        recorded.refunds.append(api_call_log_row)

    def emit_usage(self, eval_instance, api_call_log_row, row):
        recorded.usage.append(api_call_log_row)

    monkeypatch.setattr(
        eval_runner_module, "log_and_deduct_cost_for_api_request", log_api_call
    )
    monkeypatch.setattr(eval_runner_module, "refund_cost_for_api_call", refund)
    monkeypatch.setattr(EvaluationRunner, "_emit_cell_usage", emit_usage)
    monkeypatch.setattr(
        EvaluationRunner,
        "_create_eval_instance",
        lambda self, **kw: recorded.evaluator,
    )
    # Few-shot retrieval closes every Django connection; a new eval has none.
    monkeypatch.setattr(
        EvaluationRunner, "get_few_shot_examples", lambda self, *a, **kw: []
    )
    return recorded


def runner_for(eval_run):
    return EvaluationRunner(
        user_eval_metric_id=eval_run.metric.id,
        is_only_eval=True,
        source="dataset_evaluation",
        source_id=eval_run.template.id,
        source_configs={"dataset_id": str(eval_run.dataset.id), "source": "dataset"},
    )


def evaluate_one_row(eval_run, monkeypatch):
    # close_old_connections would drop the test transaction's connection.
    monkeypatch.setattr(eval_runner_module, "close_old_connections", lambda: None)
    row = eval_run.rows[0]
    runner_for(eval_run).run_evaluation_for_row(row.id)
    return Cell.objects.get(column=eval_run.eval_column, row=row, deleted=False)


def assert_declined(cell):
    assert cell.status == CellStatus.ERROR.value
    assert json.loads(cell.value_infos) == {
        "reason": PLAN_MESSAGE,
        "error_code": "RATE_LIMITED",
    }


@pytest.mark.django_db
def test_a_declined_row_is_not_evaluated_and_stores_the_plan_message(
    eval_run, limiter, monkeypatch
):
    with capture_logs() as logs:
        cell = evaluate_one_row(eval_run, monkeypatch)

    assert_declined(cell)
    assert limiter.evaluator.calls == 0
    [log] = limiter.logs
    log.save.assert_not_called()
    assert limiter.refunds == []
    assert limiter.usage == []

    assert [e for e in logs if e["event"] == "evaluation_row_usage_declined"] == [
        {
            "event": "evaluation_row_usage_declined",
            "log_level": "warning",
            "eval_id": str(eval_run.metric.id),
            "row_id": str(eval_run.rows[0].id),
            "status": DECLINED,
        }
    ]
    assert [e for e in logs if "evaluation of row" in str(e["event"])] == []
    assert all(PLAN_MESSAGE not in str(entry) for entry in logs)


@pytest.mark.django_db
@pytest.mark.parametrize("status", OTHER_STATUSES)
def test_other_refused_statuses_keep_their_error(
    eval_run, limiter, monkeypatch, status
):
    limiter.status = status

    with capture_logs() as logs:
        cell = evaluate_one_row(eval_run, monkeypatch)

    assert cell.status == CellStatus.ERROR.value
    reason = json.loads(cell.value_infos)["reason"]
    assert reason == get_error_for_api_status(status)
    assert limiter.evaluator.calls == 0
    row_errors = [e for e in logs if "evaluation of row" in str(e["event"])]
    assert [e["log_level"] for e in row_errors] == ["error"]
    assert "evaluation_row_usage_declined" not in [e["event"] for e in logs]


@pytest.mark.django_db(transaction=True)
def test_a_run_whose_rows_are_all_declined_ends_failed(eval_run, limiter):
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch("model_hub.views.eval_runner.get_mixpanel_properties", return_value={}),
        patch("model_hub.views.eval_runner.track_mixpanel_event"),
        capture_logs() as logs,
    ):
        runner_for(eval_run).run_prompt()

    eval_run.metric.refresh_from_db()
    assert eval_run.metric.status == StatusType.FAILED.value
    # The usage-specific run event is kept for log-based alerts.
    run_events = [
        e
        for e in logs
        if e["event"]
        in ("evaluation_run_all_rows_failed", "evaluation_run_usage_declined")
    ]
    assert run_events == [
        {
            "event": "evaluation_run_all_rows_failed",
            "log_level": "warning",
            "eval_id": str(eval_run.metric.id),
        },
        {
            "event": "evaluation_run_usage_declined",
            "log_level": "warning",
            "eval_id": str(eval_run.metric.id),
            "declined_rows": len(eval_run.rows),
        },
    ]
    cells = Cell.objects.filter(column=eval_run.eval_column, deleted=False)
    assert sorted(cell.row_id for cell in cells) == sorted(
        row.id for row in eval_run.rows
    )
    for cell in cells:
        assert_declined(cell)
    assert limiter.evaluator.calls == 0
    assert limiter.refunds == []
    assert limiter.usage == []


@pytest.fixture
def pre_check_allows():
    """The usage pre-check allows the run; analytics are not sent."""
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch("model_hub.views.eval_runner.get_mixpanel_properties", return_value={}),
        patch("model_hub.views.eval_runner.track_mixpanel_event"),
        patch(
            "model_hub.views.develop_dataset.get_mixpanel_properties", return_value={}
        ),
        patch("model_hub.views.develop_dataset.track_mixpanel_event"),
    ):
        yield


def status_of(metric):
    metric.refresh_from_db()
    return metric.status


def eval_cells(eval_run):
    """The metric's dataset eval cells. A batch run may use its own eval
    column, so the cells are found by the column's source, not by column."""
    return Cell.objects.filter(
        dataset=eval_run.dataset,
        column__source=SourceChoices.EVALUATION.value,
        column__source_id=str(eval_run.metric.id),
        deleted=False,
    )


def run_in_batches(eval_run):
    """One batch per row, each on its own runner, as the batch tasks run."""
    for row in eval_run.rows:
        runner_for(eval_run).run_prompt(row_ids=[row.id])


def add_eval_column(eval_run, source, source_id, value_infos, status):
    """Another column of the same metric, with one cell on the first row."""
    column = Column.objects.create(
        dataset=eval_run.dataset,
        name=f"{eval_run.metric.name}-{source}",
        data_type=DataTypeChoices.TEXT.value,
        source=source,
        source_id=source_id,
    )
    Cell.objects.create(
        dataset=eval_run.dataset,
        row=eval_run.rows[0],
        column=column,
        value="Synthetic value.",
        value_infos=json.dumps(value_infos),
        status=status,
    )
    return column


@pytest.mark.django_db(transaction=True)
def test_a_batch_run_whose_rows_are_all_declined_ends_failed(
    eval_run, limiter, pre_check_allows
):
    # A reason cell never holds the usage code; it is not an eval result.
    add_eval_column(
        eval_run,
        SourceChoices.EVALUATION_REASON.value,
        f"{eval_run.eval_column.id}-sourceid-{eval_run.metric.id}",
        {"reason": "Synthetic reason."},
        CellStatus.PASS.value,
    )

    run_in_batches(eval_run)

    assert status_of(eval_run.metric) == StatusType.FAILED.value
    cells = eval_cells(eval_run)
    assert sorted(cell.row_id for cell in cells) == sorted(
        row.id for row in eval_run.rows
    )
    for cell in cells:
        assert_declined(cell)
    assert limiter.evaluator.calls == 0
    assert limiter.refunds == []
    assert limiter.usage == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "statuses", [[NO_CREDITS, DECLINED], [DECLINED, NO_CREDITS]], ids=["last", "first"]
)
def test_a_batch_run_with_a_row_refused_for_another_reason_ends_failed(
    eval_run, limiter, pre_check_allows, statuses
):
    limiter.statuses = list(statuses)

    run_in_batches(eval_run)

    # Not every row was declined, but every eval cell failed: the run has no
    # usable score, so it does not end COMPLETED (OME-2648).
    assert status_of(eval_run.metric) == StatusType.FAILED.value
    cells = eval_cells(eval_run)
    assert sorted(cell.status for cell in cells) == [CellStatus.ERROR.value] * 2
    declined = [
        cell
        for cell in cells
        if json.loads(cell.value_infos).get("error_code") == "RATE_LIMITED"
    ]
    assert len(declined) == 1
    assert limiter.evaluator.calls == 0


@pytest.mark.django_db(transaction=True)
def test_a_declined_batch_run_completes_when_another_eval_column_has_a_result(
    eval_run, limiter, pre_check_allows
):
    # The same metric on an experiment output column, already answered.
    add_eval_column(
        eval_run,
        SourceChoices.EXPERIMENT_EVALUATION.value,
        f"{uuid.uuid4()}-{uuid.uuid4()}-sourceid-{eval_run.metric.id}",
        {"reason": "Synthetic reason."},
        CellStatus.PASS.value,
    )

    run_in_batches(eval_run)

    assert status_of(eval_run.metric) == StatusType.COMPLETED.value
    for cell in eval_cells(eval_run):
        assert_declined(cell)
    assert limiter.evaluator.calls == 0


@pytest.mark.django_db(transaction=True)
def test_a_declined_full_run_completes_when_another_eval_column_has_a_result(
    eval_run, limiter, pre_check_allows
):
    # Pins the metric-wide check of a full run in EvaluationRunner.update_cell,
    # eval_runner.py:3514 (`and self._all_eval_cells_declined(dataset)`):
    # every row of this run is declined, but another eval column of the same
    # metric already holds a result, so the run ends COMPLETED.
    # The run writes to the metric's first eval column, the fixture's.
    other_column = add_eval_column(
        eval_run,
        SourceChoices.EVALUATION.value,
        str(eval_run.metric.id),
        {"reason": "Synthetic reason."},
        CellStatus.PASS.value,
    )

    runner_for(eval_run).run_prompt()

    assert status_of(eval_run.metric) == StatusType.COMPLETED.value
    cells = Cell.objects.filter(column=eval_run.eval_column, deleted=False)
    assert sorted(cell.row_id for cell in cells) == sorted(
        row.id for row in eval_run.rows
    )
    for cell in cells:
        assert_declined(cell)
    [result] = Cell.objects.filter(column=other_column, deleted=False)
    assert result.status == CellStatus.PASS.value
    assert limiter.evaluator.calls == 0
    assert limiter.refunds == []
    assert limiter.usage == []


def rerun_rows(eval_run):
    run_evaluation_task._original_func(
        {
            "metric_ids": [str(eval_run.metric.id)],
            "row_ids": [str(row.id) for row in eval_run.rows],
        }
    )


@pytest.mark.django_db(transaction=True)
def test_a_rerun_of_rows_all_declined_ends_failed(eval_run, limiter, pre_check_allows):
    rerun_rows(eval_run)

    assert status_of(eval_run.metric) == StatusType.FAILED.value
    cells = Cell.objects.filter(column=eval_run.eval_column, deleted=False)
    assert sorted(cell.row_id for cell in cells) == sorted(
        row.id for row in eval_run.rows
    )
    for cell in cells:
        assert_declined(cell)
    assert limiter.evaluator.calls == 0
    assert limiter.refunds == []
    assert limiter.usage == []


@pytest.mark.django_db(transaction=True)
def test_a_rerun_with_a_row_refused_for_another_reason_completes(
    eval_run, limiter, pre_check_allows
):
    limiter.statuses = [DECLINED, NO_CREDITS]

    rerun_rows(eval_run)

    # The row rerun task (run_evaluation_task) keeps dev's rule: it fails a
    # metric only on a row exception or when every row was declined. The
    # every-cell-failed rule (OME-2648) covers full and batch runs only.
    assert status_of(eval_run.metric) == StatusType.COMPLETED.value
    cells = Cell.objects.filter(column=eval_run.eval_column, deleted=False)
    assert sorted(cell.status for cell in cells) == [CellStatus.ERROR.value] * 2
    declined = [
        cell
        for cell in cells
        if json.loads(cell.value_infos).get("error_code") == "RATE_LIMITED"
    ]
    assert len(declined) == 1
    assert limiter.evaluator.calls == 0


# The custom prompt evaluator's refusal of a mapping that lacks a required
# template variable (OME-2648: the seeded Groundedness column had no context).
MISSING_CONTEXT = (
    "Missing required input(s) for eval: context. "
    "Required keys: ['output', 'input', 'context']. Optional keys: []. "
    "Mapped inputs: ['output', 'input']. Map each missing key to a field "
    "in this evaluator's variable mapping."
)


class MissingMappingEvaluator(StubEvaluator):
    """Refuses every row the way the evaluator refuses a mapping that lacks a
    required key; the first ``passes`` rows are answered instead."""

    def __init__(self, passes=0):
        super().__init__()
        self.passes = passes
        # The run evaluates rows on a thread pool.
        self.lock = threading.Lock()

    def run(self, **kwargs):
        with self.lock:
            self.calls += 1
            passes = self.calls <= self.passes
        if passes:
            return SimpleNamespace(
                eval_results=[
                    {"data": "Passed", "failure": False, "reason": "Synthetic reason."}
                ]
            )
        raise MissingRequiredInputError(MISSING_CONTEXT)


@pytest.mark.django_db(transaction=True)
def test_a_run_whose_every_row_lacks_a_mapped_input_ends_failed_with_the_reason(
    eval_run, limiter, pre_check_allows
):
    limiter.status = APICallStatusChoices.PROCESSING.value
    limiter.evaluator = MissingMappingEvaluator()

    with capture_logs() as logs:
        runner_for(eval_run).run_prompt()

    events = [e["event"] for e in logs]
    assert "evaluation_run_all_rows_failed" in events
    # No row was declined for usage, so the usage event is not logged.
    assert "evaluation_run_usage_declined" not in events
    # Every cell failed, so the run does not end COMPLETED, and each cell
    # says which key to map instead of asking for a retry.
    assert status_of(eval_run.metric) == StatusType.FAILED.value
    cells = Cell.objects.filter(column=eval_run.eval_column, deleted=False)
    assert sorted(cell.row_id for cell in cells) == sorted(
        row.id for row in eval_run.rows
    )
    for cell in cells:
        assert cell.status == CellStatus.ERROR.value
        assert json.loads(cell.value_infos)["reason"] == MISSING_CONTEXT


@pytest.mark.django_db(transaction=True)
def test_a_run_with_one_scored_row_completes(eval_run, limiter, pre_check_allows):
    limiter.status = APICallStatusChoices.PROCESSING.value
    limiter.evaluator = MissingMappingEvaluator(passes=1)

    runner_for(eval_run).run_prompt()

    assert status_of(eval_run.metric) == StatusType.COMPLETED.value
    cells = Cell.objects.filter(column=eval_run.eval_column, deleted=False)
    assert sorted(cell.status for cell in cells) == sorted(
        [CellStatus.PASS.value, CellStatus.ERROR.value]
    )


BUDGET_PAUSED = SimpleNamespace(
    allowed=False,
    error_code="BUDGET_PAUSED",
    reason="Usage is paused",
    dimension="ai_credits",
    current_usage=0,
    limit=0,
    upgrade_cta=None,
)


def test_a_refused_routed_call_is_reported_once_and_still_raises(usage_refusals):
    from tfc.utils.evaluation_denials import is_final_usage_refusal

    row = MagicMock(status=APICallStatusChoices.PROCESSING.value)

    with (
        patch("ee.usage.services.metering.check_usage", return_value=BUDGET_PAUSED),
        pytest.raises(EvalConfigError, match="Usage is paused") as exc_info,
    ):
        EvaluationRunner._enforce_routed_usage_limit(
            None,
            SimpleNamespace(id="org-1"),
            "turing_large_evaluator",
            api_call_log_row=row,
        )

    assert is_final_usage_refusal(exc_info.value) is True
    assert row.status == APICallStatusChoices.ERROR.value
    row.save.assert_called_once_with(update_fields=["status"])
    usage_refusals.assert_one_warning("org-1")


@pytest.mark.django_db(transaction=True)
def test_a_refused_run_is_reported_once_and_evaluates_nothing(
    eval_run, limiter, organization, usage_refusals
):
    from tfc.utils.evaluation_denials import is_final_usage_refusal

    with (
        patch("ee.usage.services.metering.check_usage", return_value=BUDGET_PAUSED),
        pytest.raises(EvalConfigError, match="Usage is paused") as exc_info,
    ):
        runner_for(eval_run).run_prompt()

    assert is_final_usage_refusal(exc_info.value) is True
    assert status_of(eval_run.metric) == StatusType.ERROR.value
    cells = Cell.objects.filter(column=eval_run.eval_column, deleted=False)
    assert [cell.status for cell in cells] == [CellStatus.ERROR.value] * 2
    assert limiter.logs == []
    assert limiter.evaluator.calls == 0
    usage_refusals.assert_one_warning(organization.id)
