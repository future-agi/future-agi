"""A failed reconcile has no entry to log; the task itself owns the reason."""

import dataclasses
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from asgiref.sync import async_to_sync
from temporalio.exceptions import ActivityError, ApplicationError, TimeoutType
from temporalio.exceptions import TimeoutError as ActivityTimeoutError
from temporalio.testing import ActivityEnvironment

from tfc.temporal.eval_tasks import activities, workflows
from tfc.temporal.eval_tasks.types import ContinuousDrainState, EvalTaskWorkflowInput
from tracer.models.eval_task import EvalTaskStatus, RunType
from tracer.selectors.eval_tasks.row_resolver import (
    EvalTaskReadBudgetExceeded,
    EvalTaskSelectionRejected,
)
from tracer.services.eval_tasks.sampling.errors import (
    SamplingLeaseLost,
    SamplingReadPressure,
    SamplingReconcileBusy,
)

GENERIC_REASON = (
    "The evaluation task could not select rows. Check the task filters and retry."
)
BUDGET_REASON = (
    "Evaluation task row selection exceeded its read budget. "
    "Narrow the time range and retry."
)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("run_type", "error", "expected"),
    [
        (RunType.HISTORICAL, EvalTaskSelectionRejected(BUDGET_REASON), BUDGET_REASON),
        (RunType.CONTINUOUS, EvalTaskSelectionRejected(BUDGET_REASON), BUDGET_REASON),
        (RunType.HISTORICAL, EvalTaskReadBudgetExceeded(BUDGET_REASON), BUDGET_REASON),
        (
            RunType.HISTORICAL,
            EvalTaskSelectionRejected("private filter value"),
            GENERIC_REASON,
        ),
        (
            RunType.HISTORICAL,
            ApplicationError(BUDGET_REASON, type="EvalTaskDatabaseUnavailable"),
            None,
        ),
        # The sampling lease and pressure errors subclass the read-budget error,
        # so the activity reports them as EvalTaskReadBudgetExceeded. With no
        # catalog message they leave no reason (not "check the filters").
        (RunType.HISTORICAL, SamplingReconcileBusy("cohort lease held"), None),
        (RunType.HISTORICAL, SamplingLeaseLost("lease revision changed"), None),
        (RunType.HISTORICAL, SamplingReadPressure("statement timeout"), None),
        (
            RunType.HISTORICAL,
            ActivityTimeoutError(
                "worker timed out",
                type=TimeoutType.HEARTBEAT,
                last_heartbeat_details=[],
            ),
            None,
        ),
    ],
)
def test_failed_selection_reason_in_empty_logs(
    monkeypatch, eval_task, auth_client, run_type, error, expected
):
    task_id = str(eval_task.id)
    eval_task.run_type = run_type
    eval_task.save(update_fields=["run_type"])

    def reject(_task_id):
        raise error

    # Route the two real activities through the SDK's local environment. Only
    # the server's ActivityError envelope and workflow metadata are simulated.
    env = ActivityEnvironment()

    async def execute(name, arg, **options):
        if name == "set_eval_task_status_activity":
            # A workflow receives the decoded dict, never the output dataclass
            # (the historical start reads the acknowledgement as a mapping).
            ack = await env.run(activities.set_eval_task_status_activity, arg)
            return dataclasses.asdict(ack)
        assert name == "reconcile_eval_task_activity"
        try:
            return await env.run(activities.reconcile_eval_task_activity, arg)
        except (ApplicationError, ActivityTimeoutError) as exc:
            raise ActivityError(
                "Activity failed",
                scheduled_event_id=1,
                started_event_id=2,
                identity="worker",
                activity_type=name,
                activity_id="reconcile",
                retry_state=None,
            ) from exc

    monkeypatch.setattr(activities, "_reconcile_sync", reject)
    # A busy lease is waited out until the lease deadline; jump the clock past
    # it so the real busy path raises at once.
    clock = iter([0.0] + [1e12] * 10)
    monkeypatch.setattr(activities, "_busy_clock", lambda: next(clock))
    monkeypatch.setattr(activities, "_busy_wait", AsyncMock())
    monkeypatch.setattr(activities, "notify_eval_task_failed", AsyncMock())
    monkeypatch.setattr(workflows.workflow, "execute_activity", execute)
    monkeypatch.setattr(workflows.workflow, "patched", lambda _: True)
    # Called outside a workflow, workflow.now() has no event loop to read.
    monkeypatch.setattr(
        workflows.workflow, "now", lambda: datetime(2026, 1, 1, tzinfo=UTC)
    )
    monkeypatch.setattr(workflows, "_apply_labels", AsyncMock())
    monkeypatch.setattr(workflows, "_set_status", lambda _: None)
    monkeypatch.setattr(
        workflows, "_task_state", AsyncMock(return_value={"active": True})
    )
    with pytest.raises(ActivityError) as caught:
        if run_type == RunType.HISTORICAL:
            async_to_sync(workflows.HistoricalEvalTaskWorkflow().run)(
                EvalTaskWorkflowInput(task_id)
            )
        else:
            async_to_sync(workflows.ContinuousEvalTaskWorkflow().run)(
                ContinuousDrainState(task_id)
            )
    if isinstance(error, ActivityTimeoutError):
        assert isinstance(caught.value.cause, ActivityTimeoutError)
    else:
        assert isinstance(caught.value.cause, ApplicationError)
        # EvalTaskSelectionRejected also subclasses the read-budget error, so
        # it is checked first.
        if isinstance(error, ApplicationError):
            expected_type = error.type
        elif isinstance(error, EvalTaskSelectionRejected):
            expected_type = "EvalTaskSelectionRejected"
        else:
            expected_type = "EvalTaskReadBudgetExceeded"
        assert caught.value.cause.type == expected_type

    def logs():
        response = auth_client.get(
            "/tracer/eval-task/get_eval_task_logs/", {"eval_task_id": task_id}
        )
        assert response.status_code == 200
        return response.json()["result"]

    eval_task.refresh_from_db()
    expected_code = {BUDGET_REASON: "READ_BUDGET", GENERIC_REASON: "SELECTOR_ERROR"}
    assert eval_task.failure_reason == expected_code.get(expected)
    failed = logs()
    assert failed["status"] == "failed" and failed["total_count"] == 0
    assert failed["failure_reason"] == expected
    page = auth_client.get(
        "/tracer/eval-task/list_eval_tasks/", {"project_id": str(eval_task.project_id)}
    )
    assert page.status_code == 200
    row = next(row for row in page.json()["result"]["table"] if row["id"] == task_id)
    assert row["status"] == "failed" and row["failure_reason"] == expected

    # On a subsequent empty run the previous failure must not travel with
    # successful results, nor be resurrected by an unrelated failure.
    activities._set_task_status_sync(task_id, EvalTaskStatus.RUNNING)
    activities._finalize_task_sync(task_id)
    completed = logs()
    assert completed["status"] == "completed" and completed["total_count"] == 0
    assert completed["failure_reason"] is None
    activities._set_task_status_sync(task_id, EvalTaskStatus.FAILED)
    assert logs()["failure_reason"] is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "stored", "expected"),
    [
        (EvalTaskStatus.FAILED, "READ_BUDGET", BUDGET_REASON),
        (EvalTaskStatus.PENDING, "READ_BUDGET", None),
        (EvalTaskStatus.FAILED, "UNKNOWN_FUTURE_CODE", None),
    ],
)
def test_details_only_expose_a_current_failure(
    auth_client, eval_task, status, stored, expected
):
    eval_task.status = status
    eval_task.failure_reason = stored
    eval_task.save(update_fields=["status", "failure_reason"])

    response = auth_client.get(
        "/tracer/eval-task/get_eval_details/", {"eval_id": str(eval_task.pk)}
    )
    assert response.status_code == 200
    assert response.json()["result"]["failure_reason"] == expected
    response = auth_client.get(f"/tracer/eval-task/{eval_task.pk}/")
    assert response.status_code == 200
    assert response.json()["failure_reason"] == expected


@pytest.mark.django_db(transaction=True)
def test_resume_clears_reason_before_worker_starts(monkeypatch, auth_client, eval_task):
    eval_task.status = EvalTaskStatus.FAILED
    eval_task.failure_reason = "READ_BUDGET"
    eval_task.save(update_fields=["status", "failure_reason"])

    start = Mock(return_value=str(eval_task.pk))
    monkeypatch.setattr("tracer.views.eval_task.start_eval_task_workflow_sync", start)
    response = auth_client.post(
        f"/tracer/eval-task/unpause_eval_task/?eval_task_id={eval_task.pk}",
        {},
        format="json",
    )
    assert response.status_code == 200
    start.assert_called_once_with(eval_task, replace_existing=True)
    eval_task.refresh_from_db()
    assert eval_task.status == EvalTaskStatus.PENDING
    assert eval_task.failure_reason is None

    response = auth_client.get(
        "/tracer/eval-task/get_eval_task_logs/", {"eval_task_id": str(eval_task.pk)}
    )
    assert response.status_code == 200
    logs = response.json()["result"]
    assert logs["status"] == EvalTaskStatus.PENDING
    assert logs["failure_reason"] is None

    # A worker from before the migration writes only the failure status.
    eval_task.status = EvalTaskStatus.FAILED
    eval_task.save(update_fields=["status"])
    response = auth_client.get(
        "/tracer/eval-task/get_eval_task_logs/", {"eval_task_id": str(eval_task.pk)}
    )
    assert response.status_code == 200
    logs = response.json()["result"]
    assert logs["status"] == EvalTaskStatus.FAILED
    assert logs["failure_reason"] is None


@pytest.mark.django_db(transaction=True)
def test_failed_dispatch_does_not_reuse_an_older_reason(monkeypatch, eval_task):
    from tracer.views import instant_eval_scale

    # An earlier selection failure, then a restart whose dispatch fails before
    # selection runs: that new failure must not show the old diagnosis.
    eval_task.status = EvalTaskStatus.FAILED
    eval_task.failure_reason = "READ_BUDGET"
    eval_task.save(update_fields=["status", "failure_reason"])

    def refuse(*_args, **_kwargs):
        raise RuntimeError("dispatch refused")

    monkeypatch.setattr(
        "tfc.temporal.eval_tasks.client.start_eval_task_workflow_sync", refuse
    )
    monkeypatch.setattr(
        instant_eval_scale.transaction, "on_commit", lambda callback: callback()
    )
    instant_eval_scale._start_workflow_on_commit(eval_task, replace=True)
    eval_task.refresh_from_db()
    assert eval_task.status == EvalTaskStatus.FAILED
    assert eval_task.failure_reason is None
