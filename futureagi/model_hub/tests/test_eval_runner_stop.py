"""Stop on a dataset evaluation ends the run.

The rows still queued are not evaluated or charged, and the status that Stop wrote
stays. A run that crashed leaves the same ERROR status, so these tests also cover
that its retry still runs.

The tests drive the real run, thread pools and tasks on a transactional database.
The evaluator, the usage entry point and the distributed tracker are stood in.
Synthetic data only.
"""

import json
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from model_hub.models.choices import CellStatus, StatusType
from model_hub.models.develop_dataset import Cell, Row
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.tasks.user_evaluation import process_single_evaluation
from model_hub.tests.test_eval_runner_usage_declined import (
    eval_cells,
    eval_run,  # noqa: F401 - pytest fixture
    limiter,  # noqa: F401 - pytest fixture
    pre_check_allows,  # noqa: F401 - pytest fixture
    runner_for,
    status_of,
)
from model_hub.utils.eval_cell_status import mark_eval_cells_stopped
from model_hub.views.develop_dataset import run_evaluation_task
from model_hub.views.eval_runner import EvaluationRunner
from tfc.constants.api_calls import APICallStatusChoices

pytestmark = pytest.mark.django_db(transaction=True)

ROWS = 20
# The size of the runner's thread pool: the rows that can be in flight at once.
POOL_SIZE = 5
RUNNING = StatusType.RUNNING.value
COMPLETED = StatusType.COMPLETED.value
FAILED = StatusType.FAILED.value
ERROR = StatusType.ERROR.value


class FakeTracker:
    """Keeps the cancel requests in memory; nothing else is running."""

    instance_id = "test-instance"

    def __init__(self):
        self.requests = {}

    def is_running(self, eval_id):
        return False

    def mark_running(self, eval_id, runner_info=None, ttl=None):
        return True

    def mark_completed(self, eval_id, run_token=None):
        return True

    def request_cancel(self, eval_id, reason="", target=None, replacement=False):
        self.requests[str(eval_id)] = {"reason": reason}
        return True

    def get_cancel_request(self, eval_id, run_token=None, *, strict=False):
        return self.requests.get(str(eval_id))

    def should_cancel(self, eval_id, run_token=None):
        return str(eval_id) in self.requests

    def clear_cancel_flag(self, eval_id):
        return self.requests.pop(str(eval_id), None) is not None


class ActsOnFirstCall:
    """An evaluator that runs ``action`` during its first call.

    The other calls wait for it, so no worker thread can take a second row before
    the action is done.
    """

    def __init__(self, action):
        self.action = action
        self.calls = 0
        self._lock = threading.Lock()
        self._done = threading.Event()

    def run(self, **kwargs):
        with self._lock:
            self.calls += 1
            first = self.calls == 1
        if first:
            try:
                self.action()
            finally:
                self._done.set()
        else:
            assert self._done.wait(timeout=30)
        return SimpleNamespace(
            eval_results=[
                {"data": "Passed", "failure": False, "reason": "Synthetic reason."}
            ]
        )


@pytest.fixture
def tracker(monkeypatch):
    fake = FakeTracker()
    monkeypatch.setattr("tfc.utils.distributed_state.evaluation_tracker", fake)
    monkeypatch.setattr("model_hub.tasks.user_evaluation.evaluation_tracker", fake)
    return fake


@pytest.fixture
def run(
    eval_run,  # noqa: F811
    limiter,  # noqa: F811
    pre_check_allows,  # noqa: F811
    tracker,
):
    """A dataset evaluation over ROWS rows that the usage limiter allows."""
    limiter.status = APICallStatusChoices.PROCESSING.value
    limiter.evaluator = ActsOnFirstCall(lambda: None)
    input_column_id = eval_run.metric.config["mapping"]["response"]
    for order in range(len(eval_run.rows), ROWS):
        row = Row.objects.create(dataset=eval_run.dataset, order=order)
        Cell.objects.create(
            dataset=eval_run.dataset,
            row=row,
            column_id=input_column_id,
            value="Synthetic answer.",
            status=CellStatus.PASS.value,
        )
        eval_run.rows.append(row)
    with (
        patch("model_hub.tasks.user_evaluation.get_mixpanel_properties"),
        patch("model_hub.tasks.user_evaluation.track_mixpanel_event"),
    ):
        yield eval_run


def set_status(eval_run, value):  # noqa: F811
    UserEvalMetric.objects.filter(id=eval_run.metric.id).update(status=value)


def press_stop(eval_run, tracker):  # noqa: F811
    """What the Stop endpoint does, in its order. Callable from a worker thread."""
    tracker.request_cancel(eval_run.metric.id, reason="user_stopped")
    set_status(eval_run, ERROR)
    mark_eval_cells_stopped(eval_run.metric, reason="Evaluation stopped by user")


def run_task(eval_run):  # noqa: F811
    """One attempt of the task that runs a whole dataset evaluation."""
    process_single_evaluation(
        UserEvalMetric.objects.select_related("dataset", "template").get(
            id=eval_run.metric.id
        )
    )


def assert_only_rows_in_flight_were_evaluated(limiter):  # noqa: F811
    calls = limiter.evaluator.calls
    assert 1 <= calls <= POOL_SIZE
    # One charge and one usage event per call, none for the other rows.
    assert len(limiter.logs) == calls
    assert len(limiter.usage) == calls


def assert_every_cell_is_stopped(eval_run, reason):  # noqa: F811
    cells = list(eval_cells(eval_run))
    assert len(cells) == ROWS
    assert {cell.status for cell in cells} == {CellStatus.ERROR.value}
    assert {json.loads(cell.value_infos)["reason"] for cell in cells} == {reason}


@pytest.mark.parametrize("batch", [False, True], ids=["whole-dataset", "batch"])
def test_stop_during_a_run_evaluates_no_further_row(
    run,
    limiter,  # noqa: F811
    tracker,
    batch,
):
    limiter.evaluator = ActsOnFirstCall(lambda: press_stop(run, tracker))

    runner_for(run).run_prompt(row_ids=[row.id for row in run.rows] if batch else None)

    assert_only_rows_in_flight_were_evaluated(limiter)
    assert_every_cell_is_stopped(run, "Evaluation stopped by user")
    assert status_of(run.metric) == ERROR


def test_deleting_the_evaluation_during_a_run_evaluates_no_further_row(
    run,
    limiter,  # noqa: F811
):
    limiter.evaluator = ActsOnFirstCall(
        lambda: UserEvalMetric.objects.filter(id=run.metric.id).update(deleted=True)
    )

    runner_for(run).run_prompt()

    assert_only_rows_in_flight_were_evaluated(limiter)
    assert_every_cell_is_stopped(run, "Evaluation stopped")


def test_stop_during_a_rerun_of_selected_rows_evaluates_no_further_row(
    run,
    limiter,  # noqa: F811
    tracker,
):
    for row in run.rows:
        Cell.objects.create(
            dataset=run.dataset,
            row=row,
            column=run.eval_column,
            value="Passed",
            status=CellStatus.PASS.value,
        )
    limiter.evaluator = ActsOnFirstCall(lambda: press_stop(run, tracker))

    # The task writes the end status of a rerun itself, so only the rows are
    # checked here.
    run_evaluation_task._original_func(
        {
            "metric_ids": [str(run.metric.id)],
            "row_ids": [str(row.id) for row in run.rows],
        }
    )

    assert_only_rows_in_flight_were_evaluated(limiter)
    assert_every_cell_is_stopped(run, "Evaluation stopped by user")


def test_a_selected_row_of_a_stopped_evaluation_is_not_evaluated(
    run,
    limiter,  # noqa: F811
    tracker,
):
    press_stop(run, tracker)
    runner = EvaluationRunner(
        user_eval_metric_id=run.metric.id,
        is_only_eval=True,
        source="dataset_evaluation",
        update_metric_status=False,
    )

    assert runner.run_evaluation_for_row(run.rows[0].id) is False

    assert limiter.evaluator.calls == 0
    assert limiter.logs == []
    assert limiter.usage == []
    assert status_of(run.metric) == ERROR


def test_stop_while_the_run_is_queued_keeps_it_from_starting(
    run,
    limiter,  # noqa: F811
    tracker,
    auth_client,
):
    set_status(run, RUNNING)  # The scheduler sets this when it queues the task.
    response = auth_client.post(
        f"/model-hub/develops/{run.dataset.id}/stop_user_eval/{run.metric.id}/",
        {},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK

    run_task(run)

    assert limiter.evaluator.calls == 0
    assert limiter.logs == []
    assert limiter.usage == []
    assert not eval_cells(run).exists()
    assert status_of(run.metric) == ERROR
    # The task cleared the request, so it cannot stop a later run.
    assert tracker.requests == {}


def test_a_run_started_again_after_stop_evaluates_every_row(
    run,
    limiter,  # noqa: F811
    tracker,
):
    press_stop(run, tracker)
    set_status(run, RUNNING)  # Run again, while the stop request is still there.

    run_task(run)

    assert limiter.evaluator.calls == ROWS
    assert status_of(run.metric) == COMPLETED


def test_the_retry_of_a_crashed_run_evaluates_every_row(
    run,
    limiter,  # noqa: F811
    monkeypatch,
):
    update_cell = EvaluationRunner.update_cell
    crashes = [RuntimeError("synthetic crash")]

    def crash_once(self, row_ids=None):
        if crashes:
            raise crashes.pop()
        return update_cell(self, row_ids=row_ids)

    monkeypatch.setattr(EvaluationRunner, "update_cell", crash_once)

    with pytest.raises(RuntimeError, match="synthetic crash"):
        run_task(run)
    assert limiter.evaluator.calls == 0
    assert status_of(run.metric) == ERROR

    run_task(run)

    assert limiter.evaluator.calls == ROWS
    assert status_of(run.metric) == COMPLETED


@pytest.mark.parametrize("request_state", ["from-a-new-run", "unreadable"])
def test_an_error_without_a_stop_by_the_user_does_not_keep_a_run_from_starting(
    run,
    limiter,  # noqa: F811
    tracker,
    monkeypatch,
    request_state,
):
    set_status(run, ERROR)
    if request_state == "from-a-new-run":
        tracker.request_cancel(run.metric.id, reason="New evaluation requested")
    else:

        def unreadable(*args, **kwargs):
            raise ConnectionError("synthetic tracker failure")

        monkeypatch.setattr(tracker, "get_cancel_request", unreadable)

    runner_for(run).run_prompt()

    assert limiter.evaluator.calls == ROWS
    assert status_of(run.metric) == COMPLETED


def test_a_stopped_run_that_fails_afterwards_is_not_retried(run, tracker, monkeypatch):
    def stop_then_fail(self, row_ids=None):
        press_stop(run, tracker)
        raise RuntimeError("synthetic failure after the stop")

    monkeypatch.setattr(EvaluationRunner, "update_cell", stop_then_fail)

    run_task(run)  # Raising here is what makes the task retry.

    assert status_of(run.metric) == ERROR


def test_stop_after_the_last_row_keeps_its_status(
    run,
    limiter,  # noqa: F811
    tracker,
    monkeypatch,
):
    update_cell = EvaluationRunner.update_cell

    def finish_then_stop(self, row_ids=None):
        result = update_cell(self, row_ids=row_ids)
        press_stop(run, tracker)
        return result

    monkeypatch.setattr(EvaluationRunner, "update_cell", finish_then_stop)

    runner_for(run).run_prompt()

    assert limiter.evaluator.calls == ROWS
    assert {cell.status for cell in eval_cells(run)} == {CellStatus.PASS.value}
    assert status_of(run.metric) == ERROR


def test_a_stopped_run_does_not_write_the_status_of_the_next_run(
    run, tracker, monkeypatch
):
    def stop_then_run_again(self, row_ids=None):
        press_stop(run, tracker)
        assert self._stopped_before_call(run.dataset, run.eval_column, run.rows[0])
        set_status(run, RUNNING)
        assert self._stopped_before_call(run.dataset, run.eval_column, run.rows[1])
        return False

    monkeypatch.setattr(EvaluationRunner, "update_cell", stop_then_run_again)

    runner_for(run).run_prompt()

    assert status_of(run.metric) == RUNNING


@pytest.mark.parametrize("final_status", [COMPLETED, FAILED])
def test_the_end_of_a_dataset_run_never_replaces_the_stopped_status(run, final_status):
    runner = runner_for(run)
    # A Stop that lands after the run's last check, just before its last write.
    set_status(run, ERROR)

    runner._write_final_status(final_status)

    assert status_of(run.metric) == ERROR
    assert runner.user_eval_metric.status == RUNNING


def test_the_end_of_an_experiment_run_still_replaces_an_error(run):
    runner = EvaluationRunner(
        user_eval_metric_id=run.metric.id,
        source="experiment",
        source_configs={"experiment_id": "00000000-0000-0000-0000-000000000001"},
    )
    set_status(run, ERROR)

    runner._write_final_status(COMPLETED)

    assert status_of(run.metric) == COMPLETED


def test_a_row_set_running_just_after_stop_keeps_its_earlier_score(run):
    row = run.rows[0]
    cell = Cell.objects.create(
        dataset=run.dataset,
        row=row,
        column=run.eval_column,
        value="Passed",
        status=CellStatus.RUNNING.value,
    )
    runner = runner_for(run)
    set_status(run, ERROR)

    assert runner._stopped_before_call(run.dataset, run.eval_column, row) is True

    cell.refresh_from_db()
    assert cell.status == CellStatus.ERROR.value
    assert cell.value == "Passed"
    assert json.loads(cell.value_infos)["reason"] == "Evaluation stopped"
