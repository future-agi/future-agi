"""A refused evaluation of selected dataset rows stops before it scores.

These tests run the real dataset task, evaluation runner, usage gate and cell
writes on database rows. Only outside boundaries are replaced: the usage
ledger and usage emitter (the optional usage package), the token counter,
feedback retrieval and the evaluator's model call.
"""

import json
import uuid
from concurrent.futures import Future
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.error_localizer_model import ErrorLocalizerTask
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from tfc.constants.api_calls import APICallStatusChoices
from tfc.utils.error_codes import (
    get_error_for_api_status,
    get_error_message,
    get_specific_error_message,
)
from tfc.utils.evaluation_denials import EvaluationDenied, EvaluationRateLimited

pytestmark = pytest.mark.django_db

SCORE = "0.25"
EXPLANATION = "Selected row explanation"
NO_REASON = "No reasoning available. Please rerun the evaluation."
PROCESSING = APICallStatusChoices.PROCESSING.value
SUCCESS = APICallStatusChoices.SUCCESS.value
ERROR = APICallStatusChoices.ERROR.value
RATE_LIMITED = APICallStatusChoices.RATE_LIMITED.value


class _UsageEntry:
    """The usage log row the ledger returns for one evaluation attempt."""

    def __init__(self, status):
        self.log_id = uuid.uuid4()
        self.status = status
        self.config = json.dumps({})
        self.saved_statuses = []

    def save(self, update_fields=None):
        self.saved_statuses.append(self.status)


class _UsageLedger:
    """Opens one usage entry per attempt, with the status the ledger decided."""

    def __init__(self):
        self.status = PROCESSING
        self.queue = []
        self.entries = []

    def __call__(self, organization, api_call_type, **kwargs):
        status = self.queue.pop(0) if self.queue else self.status
        entry = _UsageEntry(status)
        self.entries.append(entry)
        return entry


@pytest.fixture
def dataset(organization, workspace):
    dataset = Dataset.objects.create(
        name="Selected rows",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    dataset.column_order = []
    dataset.save()
    return dataset


@pytest.fixture
def output_column(dataset):
    column = Column.objects.create(
        name="Output Column",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order.append(str(column.id))
    dataset.save()
    return column


@pytest.fixture
def rows(dataset, output_column):
    created = []
    for order in range(3):
        row = Row.objects.create(dataset=dataset, order=order)
        Cell.objects.create(
            dataset=dataset,
            column=output_column,
            row=row,
            value="Test output value",
        )
        created.append(row)
    return created


@pytest.fixture
def metric(dataset, organization, workspace, output_column):
    template = EvalTemplate.objects.create(
        name="selected-row-template",
        organization=organization,
        workspace=workspace,
        criteria="Evaluate the following: {{output}}",
        model="gpt-4",
        config={"eval_type_id": "CustomPromptEvaluator"},
    )
    # Localization is saved on for the binding, so every scored row is
    # explained and a refused row is visibly not.
    return UserEvalMetric.objects.create(
        name="Selected evaluation",
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        template=template,
        status=StatusType.COMPLETED.value,
        error_localizer=True,
        config={
            "mapping": {"output": str(output_column.id)},
            "config": {},
            "reason_column": True,
        },
    )


@pytest.fixture
def results(metric, rows):
    """The binding's score and reason columns, with an earlier result per row."""
    score = Column.objects.create(
        dataset=metric.dataset,
        name=metric.name,
        data_type=DataTypeChoices.FLOAT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
    )
    reason = Column.objects.create(
        dataset=metric.dataset,
        name=f"{metric.name}-reason",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION_REASON.value,
        source_id=f"{score.id}-sourceid-{metric.id}",
    )
    for row in rows:
        for column, value in ((score, "1.0"), (reason, "Earlier explanation")):
            Cell.objects.create(
                dataset=metric.dataset,
                column=column,
                row=row,
                value=value,
                value_infos={"earlier": True},
                status=CellStatus.PASS.value,
            )
    return SimpleNamespace(score=score, reason=reason)


@pytest.fixture
def selected_run(monkeypatch):
    """The real selected-row task, with rows run inline on the test connection."""
    from model_hub.views import develop_dataset, eval_runner
    from model_hub.views.eval_runner import EvaluationRunner

    def submit(function, *args, **kwargs):
        future = Future()
        try:
            future.set_result(function(*args, **kwargs))
        except Exception as error:
            future.set_exception(error)
        return future

    @contextmanager
    def executor(**kwargs):
        yield SimpleNamespace(submit=submit)

    monkeypatch.setattr(develop_dataset, "ThreadPoolExecutor", executor)
    monkeypatch.setattr(develop_dataset, "close_old_connections", lambda: None)
    monkeypatch.setattr(eval_runner, "close_old_connections", lambda: None)
    ledger = _UsageLedger()
    refunds = MagicMock()
    monkeypatch.setattr(eval_runner, "log_and_deduct_cost_for_api_request", ledger)
    monkeypatch.setattr(eval_runner, "refund_cost_for_api_call", refunds)
    usage = SimpleNamespace(allowed=True)
    result = SimpleNamespace(eval_results=[{"data": 0.25, "reason": EXPLANATION}])
    evaluator = SimpleNamespace(format_result=lambda response, template: SCORE)
    allowed = (
        result,
        ["required_keys", "output"],
        [["output"], "Test output value"],
        {"rule_prompt": "Evaluate the selected output"},
        evaluator,
        None,
    )
    with (
        patch("ee.usage.services.metering.check_usage", return_value=usage),
        patch.object(develop_dataset, "get_mixpanel_properties", return_value={}),
        patch.object(develop_dataset, "track_mixpanel_event"),
        patch.object(EvaluationRunner, "_get_input_token_count", return_value=1),
        patch.object(EvaluationRunner, "get_few_shot_examples", return_value=[]),
        patch.object(EvaluationRunner, "_emit_cell_usage") as emitted,
        patch.object(
            EvaluationRunner, "_run_evaluation", return_value=allowed
        ) as evaluate,
    ):
        yield SimpleNamespace(
            run=develop_dataset.run_evaluation_task._original_func,
            usage=usage,
            ledger=ledger,
            refunds=refunds,
            emitted=emitted,
            evaluate=evaluate,
        )


def _run(selected_run, metric, rows):
    return selected_run.run(
        {"metric_ids": [str(metric.id)], "row_ids": [str(row.id) for row in rows]}
    )


def _cell(column, row):
    return Cell.objects.get(column=column, row=row, deleted=False)


def _infos(cell):
    infos = cell.value_infos
    return json.loads(infos) if isinstance(infos, str) else infos


def _snapshot(rows):
    return list(
        Cell.objects.filter(row__in=rows)
        .order_by("row_id", "column_id")
        .values_list("id", "row_id", "column_id", "value", "value_infos", "status")
    )


def _localizations(metric):
    return ErrorLocalizerTask.objects.filter(eval_template=metric.template)


def _assert_scored(results, row):
    score_cell = _cell(results.score, row)
    reason_cell = _cell(results.reason, row)
    assert (score_cell.value, score_cell.status) == (SCORE, CellStatus.PASS.value)
    assert (reason_cell.value, reason_cell.status) == (
        EXPLANATION,
        CellStatus.PASS.value,
    )
    return score_cell


def _assert_refused(results, row, expected_infos):
    for column in (results.score, results.reason):
        assert Cell.objects.filter(column=column, row=row).count() == 1
    score_cell = _cell(results.score, row)
    assert (score_cell.value, score_cell.status) == (
        CellStatus.ERROR.value,
        CellStatus.ERROR.value,
    )
    assert _infos(score_cell) == expected_infos
    reason_cell = _cell(results.reason, row)
    assert (reason_cell.value, reason_cell.status) == (
        NO_REASON,
        CellStatus.ERROR.value,
    )
    assert not Cell.objects.filter(
        column__in=[results.score, results.reason],
        row=row,
        status=CellStatus.PASS.value,
    ).exists()


@pytest.mark.parametrize(
    "ledger_status, error_code",
    [
        pytest.param(RATE_LIMITED, "RATE_LIMITED", id="rate-limited"),
        pytest.param(
            APICallStatusChoices.RESOURCE_LIMIT.value, None, id="resource-limit"
        ),
    ],
)
def test_ledger_refusal_stops_selected_row_before_the_evaluator(
    selected_run, metric, rows, results, ledger_status, error_code
):
    row, _, unselected = rows
    before = _snapshot([unselected])
    selected_run.ledger.status = ledger_status
    reason_text = get_error_for_api_status(ledger_status)
    if ledger_status == RATE_LIMITED:
        assert reason_text == get_error_message("RATE_LIMIT_REACHED")
    expected_infos = {"reason": reason_text}
    if error_code:
        expected_infos["error_code"] = error_code

    for attempt in (1, 2):
        # A refusal is recorded on the row; the task does not raise, so the
        # worker has nothing to retry on its own.
        assert _run(selected_run, metric, [row]) is None

        # One usage entry per attempt. The ledger's refusal stays as written:
        # it is never rewritten, refunded or followed by a usage event.
        assert [entry.status for entry in selected_run.ledger.entries] == [
            ledger_status
        ] * attempt
        assert all(not e.saved_statuses for e in selected_run.ledger.entries)
        selected_run.refunds.assert_not_called()
        selected_run.emitted.assert_not_called()
        selected_run.evaluate.assert_not_called()
        _assert_refused(results, row, expected_infos)
        assert not _localizations(metric).exists()
        assert _snapshot([unselected]) == before


@pytest.mark.parametrize(
    "make_denial, error_code",
    [
        pytest.param(EvaluationRateLimited, "RATE_LIMITED", id="rate-limited"),
        pytest.param(
            lambda: EvaluationDenied(
                "Evaluation budget is paused.", code="BUDGET_PAUSED"
            ),
            None,
            id="budget-paused",
        ),
        pytest.param(
            lambda: EvaluationDenied("Usage is blocked", code="PAYMENT_REQUIRED"),
            None,
            id="policy-denied",
        ),
    ],
)
def test_evaluator_refusal_releases_its_entry_without_a_score(
    selected_run, metric, rows, results, make_denial, error_code
):
    row, _, unselected = rows
    before = _snapshot([unselected])
    denial = make_denial()
    selected_run.evaluate.side_effect = denial
    reason_text = get_specific_error_message(denial)
    if isinstance(denial, EvaluationRateLimited):
        assert reason_text == get_error_message("RATE_LIMIT_REACHED")
    expected_infos = {"reason": reason_text}
    if error_code:
        expected_infos["error_code"] = error_code

    for attempt in (1, 2):
        assert _run(selected_run, metric, [row]) is None

        # Each attempt asks the evaluator once and opens one usage entry. The
        # refused entry is closed as an error and released once; no usage
        # event follows it.
        assert selected_run.evaluate.call_count == attempt
        entries = selected_run.ledger.entries
        assert [entry.status for entry in entries] == [ERROR] * attempt
        assert [entry.saved_statuses for entry in entries] == [[ERROR]] * attempt
        assert selected_run.refunds.call_args_list == [
            call(entry, config={"evaluation_id": str(metric.id)}) for entry in entries
        ]
        selected_run.emitted.assert_not_called()
        _assert_refused(results, row, expected_infos)
        assert not _localizations(metric).exists()
        assert _snapshot([unselected]) == before


def test_retrying_a_refused_row_does_not_rescore_its_neighbour(
    selected_run, metric, rows, results
):
    allowed_row, refused_row, unselected = rows
    before = _snapshot([unselected])
    selected_run.ledger.queue = [PROCESSING, RATE_LIMITED]

    assert _run(selected_run, metric, [allowed_row, refused_row]) is None

    first, refused = selected_run.ledger.entries
    assert first.status == SUCCESS
    assert refused.status == RATE_LIMITED
    assert refused.saved_statuses == []
    selected_run.refunds.assert_not_called()
    assert selected_run.evaluate.call_count == 1
    assert selected_run.emitted.call_count == 1
    assert selected_run.emitted.call_args.args[1] is first
    allowed_cell = _assert_scored(results, allowed_row)
    refused_cell = _cell(results.score, refused_row)
    assert (refused_cell.value, refused_cell.status) == (
        CellStatus.ERROR.value,
        CellStatus.ERROR.value,
    )
    localized = _localizations(metric).get()
    assert localized.source_id == allowed_cell.id
    assert localized.eval_result == SCORE
    assert localized.metadata["log_id"] == str(first.log_id)
    metric.refresh_from_db()
    assert metric.status == StatusType.COMPLETED.value
    scored_before_retry = _snapshot([allowed_row])

    # The usage window reopens and only the refused row is selected again.
    assert _run(selected_run, metric, [refused_row]) is None

    assert len(selected_run.ledger.entries) == 3
    retried = selected_run.ledger.entries[2]
    assert retried.status == SUCCESS
    assert refused.saved_statuses == []
    selected_run.refunds.assert_not_called()
    assert selected_run.evaluate.call_count == 2
    assert selected_run.emitted.call_count == 2
    assert selected_run.emitted.call_args.args[1] is retried
    retried_cell = _assert_scored(results, refused_row)
    assert retried_cell.id == refused_cell.id
    # The row scored in the first run is neither rewritten nor explained again.
    assert _snapshot([allowed_row]) == scored_before_retry
    localized.refresh_from_db()
    assert localized.metadata["log_id"] == str(first.log_id)
    assert _localizations(metric).count() == 2
    assert _localizations(metric).filter(source_id=retried_cell.id).exists()
    assert _snapshot([unselected]) == before
    metric.refresh_from_db()
    assert metric.status == StatusType.COMPLETED.value


@pytest.mark.parametrize(
    "binding_enabled, run_config, template_enabled, localized",
    [
        pytest.param(True, None, False, True, id="binding-on"),
        pytest.param(False, None, False, False, id="binding-off"),
        # The saved run setting wins over the binding and template flags.
        pytest.param(
            True, {"error_localizer_enabled": False}, True, False, id="run-setting-off"
        ),
    ],
)
def test_allowed_selected_row_keeps_score_reason_and_saved_localization(
    selected_run,
    metric,
    rows,
    results,
    binding_enabled,
    run_config,
    template_enabled,
    localized,
):
    row, _, unselected = rows
    before = _snapshot([unselected])
    metric.template.error_localizer_enabled = template_enabled
    metric.template.save(update_fields=["error_localizer_enabled"])
    metric.error_localizer = binding_enabled
    if run_config is not None:
        metric.config = {**metric.config, "run_config": run_config}
    metric.save(update_fields=["error_localizer", "config"])

    assert _run(selected_run, metric, [row]) is None

    score_cell = _assert_scored(results, row)
    assert results.reason.source_id == f"{results.score.id}-sourceid-{metric.id}"
    assert (
        Column.objects.filter(
            dataset=metric.dataset,
            source__in=[
                SourceChoices.EVALUATION.value,
                SourceChoices.EVALUATION_REASON.value,
            ],
        ).count()
        == 2
    )
    (entry,) = selected_run.ledger.entries
    assert entry.status == SUCCESS
    selected_run.refunds.assert_not_called()
    assert selected_run.evaluate.call_count == 1
    assert selected_run.emitted.call_count == 1
    assert selected_run.emitted.call_args.args[1] is entry
    tasks = list(_localizations(metric))
    assert [task.source_id for task in tasks] == ([score_cell.id] if localized else [])
    assert _snapshot([unselected]) == before
    metric.refresh_from_db()
    assert metric.status == StatusType.COMPLETED.value


def test_paused_budget_refuses_selected_rows_before_any_usage_entry(
    selected_run, metric, rows, results
):
    row = rows[0]
    selected_run.usage.__dict__.update(
        allowed=False,
        reason="Evaluation budget is paused.",
        error_code="BUDGET_PAUSED",
        dimension="evaluations",
        current_usage=10,
        limit=10,
        upgrade_cta=None,
    )

    for _attempt in (1, 2):
        assert _run(selected_run, metric, [row]) is None

        assert selected_run.ledger.entries == []
        selected_run.evaluate.assert_not_called()
        selected_run.emitted.assert_not_called()
        for column in (results.score, results.reason):
            assert Cell.objects.filter(column=column, row=row).count() == 1
            cell = _cell(column, row)
            assert (cell.value, cell.status) == (
                "Evaluation budget is paused.",
                CellStatus.ERROR.value,
            )
            assert _infos(cell)["error_code"] == "BUDGET_PAUSED"
            assert _infos(cell)["reason"] == "Evaluation budget is paused."
        assert not _localizations(metric).exists()
        metric.refresh_from_db()
        assert metric.status == StatusType.FAILED.value

    selected_run.usage.allowed = True
    assert _run(selected_run, metric, [row]) is None

    score_cell = _assert_scored(results, row)
    (entry,) = selected_run.ledger.entries
    assert entry.status == SUCCESS
    assert selected_run.evaluate.call_count == 1
    assert selected_run.emitted.call_count == 1
    assert [task.source_id for task in _localizations(metric)] == [score_cell.id]
    metric.refresh_from_db()
    assert metric.status == StatusType.COMPLETED.value
