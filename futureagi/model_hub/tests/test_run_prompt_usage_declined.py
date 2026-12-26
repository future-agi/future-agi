"""A run-prompt row the usage limiter declines is never sent to the model.

The usage entry point (log_and_deduct_cost_for_api_request) answers with the
limiter's rate_limited API call row. The model client class and the usage emit
are replaced, so the tests can assert neither is called. The run-level tests
drive the real thread pool, so they use a transactional database. Synthetic
data only.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from structlog.testing import capture_logs

from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.run_prompt import RunPrompter
from model_hub.views.run_prompt import RunPrompts, run_all_prompts_task
from tfc.constants.api_calls import APICallStatusChoices
from tfc.utils.error_codes import get_error_for_api_status

# Literal text: this is what users see in the cell.
PLAN_MESSAGE = "Rate limit reached. Please try again later or upgrade your plan."
DECLINED = APICallStatusChoices.RATE_LIMITED.value
OTHER_STATUSES = [
    status
    for status in APICallStatusChoices.values
    if status not in (DECLINED, APICallStatusChoices.PROCESSING.value)
]


@pytest.fixture
def prompt_run(organization, workspace):
    """A RUNNING run-prompt column over a two-row dataset."""
    dataset = Dataset.objects.create(
        name="usage-declined dataset",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
    )
    rows = [Row.objects.create(dataset=dataset, order=index) for index in range(2)]
    run_prompter = RunPrompter.objects.create(
        name="usage-declined column",
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        status=StatusType.RUNNING.value,
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": "Say hello"}],
    )
    return SimpleNamespace(dataset=dataset, rows=rows, run_prompter=run_prompter)


def saved_column(prompt_run):
    return Column.objects.create(
        name="usage-declined column",
        dataset=prompt_run.dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
        source_id=str(prompt_run.run_prompter.id),
    )


@pytest.fixture
def limiter():
    """The usage entry point answers with one API call row per call, its status
    taken in order from ``statuses`` (the limiter's rate_limited row once the
    list is empty)."""
    recorded = SimpleNamespace(statuses=[], logs=[])

    def log_api_call(*args, **kwargs):
        status = recorded.statuses.pop(0) if recorded.statuses else DECLINED
        log = MagicMock(status=status)
        recorded.logs.append(log)
        return log

    with (
        patch(
            "model_hub.views.run_prompt.log_and_deduct_cost_for_api_request",
            side_effect=log_api_call,
        ),
        patch("model_hub.views.run_prompt.RunPrompt") as client,
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        recorded.client = client
        recorded.emit = emit
        yield recorded


def process_one_row(prompt_run, column):
    with patch("model_hub.views.run_prompt.close_old_connections"):
        runner = RunPrompts(prompt_run.run_prompter.id)
        runner.load_run_prompt_id()
        return runner.process_row(prompt_run.rows[0], column, edit_mode=True)


def assert_declined_cells(column, rows):
    cells = Cell.objects.filter(column=column, deleted=False)
    assert sorted(cell.row_id for cell in cells) == sorted(row.id for row in rows)
    for cell in cells:
        assert cell.status == CellStatus.ERROR.value
        assert cell.value == PLAN_MESSAGE
        assert json.loads(cell.value_infos) == {
            "reason": PLAN_MESSAGE,
            "error_code": "RATE_LIMITED",
        }


@pytest.mark.django_db
def test_a_declined_row_is_not_sent_and_stores_the_plan_message(prompt_run, limiter):
    column = saved_column(prompt_run)

    with capture_logs() as logs:
        declined = process_one_row(prompt_run, column)

    assert declined is True
    limiter.client.assert_not_called()
    limiter.emit.assert_not_called()
    [log] = limiter.logs
    log.save.assert_not_called()
    assert_declined_cells(column, prompt_run.rows[:1])

    row_logs = [e for e in logs if str(e["event"]).startswith("RunPrompts_")]
    assert [e for e in row_logs if e["log_level"] in ("error", "critical")] == []
    assert [e for e in row_logs if e["log_level"] == "warning"] == [
        {
            "event": "RunPrompts_process_row_usage_declined",
            "log_level": "warning",
            "run_prompt_id": str(prompt_run.run_prompter.id),
            "row_id": str(prompt_run.rows[0].id),
            "status": DECLINED,
        }
    ]
    assert all(PLAN_MESSAGE not in str(entry) for entry in logs)


@pytest.mark.django_db
@pytest.mark.parametrize("status", OTHER_STATUSES)
def test_other_refused_statuses_keep_their_error(prompt_run, limiter, status):
    limiter.statuses = [status]
    column = saved_column(prompt_run)

    with capture_logs() as logs:
        declined = process_one_row(prompt_run, column)

    assert declined is False
    limiter.client.assert_not_called()
    cell = Cell.objects.get(column=column, row=prompt_run.rows[0], deleted=False)
    assert cell.status == CellStatus.ERROR.value
    assert json.loads(cell.value_infos) == {"reason": get_error_for_api_status(status)}
    events = [(e["event"], e["log_level"]) for e in logs]
    assert ("RunPrompts_process_row_api_call_status_invalid", "error") in events
    assert "RunPrompts_process_row_usage_declined" not in [e for e, _ in events]


@pytest.mark.django_db(transaction=True)
def test_a_run_whose_rows_are_all_declined_ends_failed(prompt_run, limiter):
    RunPrompts(prompt_run.run_prompter.id).run_prompt()

    prompt_run.run_prompter.refresh_from_db()
    assert prompt_run.run_prompter.status == StatusType.FAILED.value
    column = Column.objects.get(
        source_id=str(prompt_run.run_prompter.id), deleted=False
    )
    assert_declined_cells(column, prompt_run.rows)
    limiter.client.assert_not_called()
    limiter.emit.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_a_run_with_one_answered_row_completes(prompt_run, limiter):
    # One worker, so the rows ask the usage entry point in row order.
    prompt_run.run_prompter.concurrency = 1
    prompt_run.run_prompter.save(update_fields=["concurrency"])
    limiter.statuses = [DECLINED, APICallStatusChoices.PROCESSING.value]
    limiter.client.return_value.litellm_response.return_value = (
        "Hello",
        {"data": {"response": "Hello"}},
    )

    RunPrompts(prompt_run.run_prompter.id).run_prompt()

    prompt_run.run_prompter.refresh_from_db()
    assert prompt_run.run_prompter.status == StatusType.COMPLETED.value
    column = Column.objects.get(
        source_id=str(prompt_run.run_prompter.id), deleted=False
    )
    cells = Cell.objects.filter(column=column, deleted=False)
    statuses = sorted(cells.values_list("status", flat=True))
    assert statuses == sorted([CellStatus.ERROR.value, CellStatus.PASS.value])
    limiter.client.assert_called_once()


# Reruns use the full run's worker threads, which need committed rows.
@pytest.mark.django_db(transaction=True)
def test_a_rerun_of_rows_all_declined_ends_failed(prompt_run, limiter):
    column = saved_column(prompt_run)

    with patch("model_hub.views.run_prompt.close_old_connections"):
        run_all_prompts_task._original_func(
            [str(prompt_run.run_prompter.id)],
            [str(row.id) for row in prompt_run.rows],
        )

    prompt_run.run_prompter.refresh_from_db()
    assert prompt_run.run_prompter.status == StatusType.FAILED.value
    assert_declined_cells(column, prompt_run.rows)
    limiter.client.assert_not_called()
    limiter.emit.assert_not_called()
