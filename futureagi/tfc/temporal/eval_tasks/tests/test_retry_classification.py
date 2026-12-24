"""Pure workflow-side classification for exhausted reconcile activities."""

from types import SimpleNamespace

import pytest
from temporalio.exceptions import ActivityError, ApplicationError

from tfc.temporal.eval_tasks.types import ContinuousDrainState, EvalTaskWorkflowInput
from tfc.temporal.eval_tasks.workflows import (
    _CONTINUOUS_RECONCILE_BUDGET_DEFERRAL_PATCH,
    _CONTINUOUS_SELECTION_DEFERRAL_PATCH,
    _CONTINUOUS_SELECTION_PAUSE_PATCH,
    _HISTORICAL_UNREADABLE_SELECTION_PATCH,
    ContinuousEvalTaskWorkflow,
    HistoricalEvalTaskWorkflow,
    _is_retryable_reconcile_budget_error,
    _is_selection_deferred_error,
    _reconcile_continuous,
)


def _activity_error(cause: Exception) -> ActivityError:
    error = ActivityError(
        "reconcile failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="reconcile_eval_task_activity",
        activity_id="activity-id",
        retry_state=None,
    )
    error.__cause__ = cause
    return error


def test_only_retryable_read_budget_activity_error_is_deferred() -> None:
    assert _is_retryable_reconcile_budget_error(
        _activity_error(
            ApplicationError(
                "temporary CH pressure",
                type="EvalTaskReadBudgetExceeded",
                non_retryable=False,
            )
        )
    )


def test_deterministic_selection_rejection_is_not_deferred() -> None:
    assert not _is_retryable_reconcile_budget_error(
        _activity_error(
            ApplicationError(
                "unsupported filter",
                type="EvalTaskSelectionRejected",
                non_retryable=True,
            )
        )
    )


def test_wrong_failure_shapes_are_not_deferred() -> None:
    assert not _is_retryable_reconcile_budget_error(RuntimeError("programming error"))
    assert not _is_retryable_reconcile_budget_error(
        _activity_error(ApplicationError("other", type="OtherError"))
    )


@pytest.mark.asyncio
async def test_new_history_records_patch_and_defers_retryable_budget(
    monkeypatch,
) -> None:
    import tfc.temporal.eval_tasks.workflows as workflows

    failure = _activity_error(
        ApplicationError(
            "temporary CH pressure",
            type="EvalTaskReadBudgetExceeded",
            non_retryable=False,
        )
    )
    patch_ids: list[str] = []

    async def fail_reconcile(_task_id: str) -> None:
        raise failure

    def patched(patch_id: str) -> bool:
        patch_ids.append(patch_id)
        return True

    monkeypatch.setattr(workflows, "_reconcile", fail_reconcile)
    monkeypatch.setattr(workflows.workflow, "patched", patched)

    assert await _reconcile_continuous("task-id") is False
    assert patch_ids == [_CONTINUOUS_RECONCILE_BUDGET_DEFERRAL_PATCH]


@pytest.mark.asyncio
async def test_legacy_history_without_patch_preserves_terminal_failure(
    monkeypatch,
) -> None:
    import tfc.temporal.eval_tasks.workflows as workflows

    failure = _activity_error(
        ApplicationError(
            "temporary CH pressure",
            type="EvalTaskReadBudgetExceeded",
            non_retryable=False,
        )
    )

    async def fail_reconcile(_task_id: str) -> None:
        raise failure

    monkeypatch.setattr(workflows, "_reconcile", fail_reconcile)
    monkeypatch.setattr(workflows.workflow, "patched", lambda _patch_id: False)

    with pytest.raises(ActivityError) as captured:
        await _reconcile_continuous("task-id")
    assert captured.value is failure


@pytest.mark.asyncio
async def test_eventual_reconcile_success_reaps_before_first_claim(monkeypatch) -> None:
    """Initial deferral cannot drain; recovery reaps crash leftovers once."""

    import tfc.temporal.eval_tasks.workflows as workflows

    events: list[str] = []
    reconcile_results = iter((False, True))

    async def record_async(name: str):
        events.append(name)

    async def reconcile(_task_id: str) -> bool:
        result = next(reconcile_results)
        events.append(f"reconcile:{result}")
        return result

    async def task_state(_task_id: str) -> dict:
        events.append("state")
        return {"active": True, "status": "running"}

    async def claim(_task_id: str, _n: int) -> dict:
        events.append("claim")
        raise RuntimeError("stop after proving claim order")

    async def sleep(_self, _seconds: int) -> None:
        events.append("sleep")

    monkeypatch.setattr(
        workflows, "_apply_labels", lambda _task_id: record_async("labels")
    )
    monkeypatch.setattr(
        workflows, "_set_status", lambda _status: events.append("status")
    )
    monkeypatch.setattr(
        workflows, "_mark_running", lambda _task_id: record_async("mark")
    )
    monkeypatch.setattr(workflows, "_reconcile_continuous", reconcile)
    monkeypatch.setattr(
        workflows, "_reap", lambda _task_id, **_kwargs: record_async("reap")
    )
    monkeypatch.setattr(workflows, "_task_state", task_state)
    monkeypatch.setattr(workflows, "_claim", claim)
    monkeypatch.setattr(ContinuousEvalTaskWorkflow, "_sleep_or_recheck", sleep)

    workflow = ContinuousEvalTaskWorkflow()
    with pytest.raises(RuntimeError, match="stop after proving claim order"):
        await workflow._run(ContinuousDrainState(task_id="task-id"))

    assert events == [
        "labels",
        "status",
        "mark",
        "reconcile:False",
        "state",
        "sleep",
        "state",
        "reconcile:True",
        "state",
        "reap",
        "claim",
    ]


def _backoff_seconds(policy) -> float:
    """Total wait across every retry the policy allows."""
    total, delay = 0.0, policy.initial_interval.total_seconds()
    for _ in range(policy.maximum_attempts - 1):
        total += min(delay, policy.maximum_interval.total_seconds())
        delay *= policy.backoff_coefficient
    return total


def test_control_retries_outlast_a_database_outage() -> None:
    """One exhausted control activity fails the whole workflow, so the retry
    window must cover a connection-pooler restart or a database failover."""
    from tfc.temporal.eval_tasks.workflows import CONTROL_RETRY_POLICY

    assert _backoff_seconds(CONTROL_RETRY_POLICY) >= 5 * 60


def test_reconcile_keeps_its_short_retry_window() -> None:
    """Reconcile reads ClickHouse; longer retries there only add read pressure."""
    from tfc.temporal.eval_tasks.workflows import RECONCILE_RETRY_POLICY

    assert _backoff_seconds(RECONCILE_RETRY_POLICY) <= 60


def test_production_attempt_counts_are_pinned() -> None:
    """The outage tests shorten only the timers and read these counts from the
    policies, so a changed count would pass them silently. Pin them here."""
    from tfc.temporal.eval_tasks.workflows import (
        CONTROL_RETRY_POLICY,
        RECONCILE_RETRY_POLICY,
    )

    assert CONTROL_RETRY_POLICY.maximum_attempts == 12
    assert RECONCILE_RETRY_POLICY.maximum_attempts == 5


def _claim_error(error_type: str, non_retryable: bool) -> ActivityError:
    error = ActivityError(
        "claim failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="claim_eval_batch_activity",
        activity_id="activity-id",
        retry_state=None,
    )
    error.__cause__ = ApplicationError(
        "synthetic", type=error_type, non_retryable=non_retryable
    )
    return error


def test_only_a_non_retryable_lost_claim_reply_is_an_unknown_outcome() -> None:
    from tfc.temporal.eval_tasks.workflows import _is_claim_outcome_unknown

    assert _is_claim_outcome_unknown(_claim_error("EvalTaskClaimOutcomeUnknown", True))
    assert not _is_claim_outcome_unknown(
        _claim_error("EvalTaskClaimOutcomeUnknown", False)
    )
    assert not _is_claim_outcome_unknown(
        _claim_error("EvalTaskDatabaseUnavailable", False)
    )
    assert not _is_claim_outcome_unknown(ApplicationError("x", non_retryable=True))


def test_lost_claim_reply_waits_are_bounded_and_kept_apart_from_idle_waits() -> None:
    """Twelve lost replies in a row, ten-minute waits each, then the drain fails.

    The marker and the cap decide between sleeping and raising, so changing
    either needs a new ``workflow.patched`` marker.
    """
    from tfc.temporal.eval_tasks.workflows import (
        _HISTORICAL_CLAIM_OUTCOME_UNKNOWN_PATCH,
        _MAX_CLAIM_OUTCOME_UNKNOWN_WAITS,
    )

    assert _MAX_CLAIM_OUTCOME_UNKNOWN_WAITS == 12
    assert (
        _HISTORICAL_CLAIM_OUTCOME_UNKNOWN_PATCH
        == "historical-eval-claim-outcome-unknown-v1"
    )


# =============================================================================
# Row selection that span content refused
# =============================================================================


def _deferred_selection(*, non_retryable: bool = False) -> ActivityError:
    return _activity_error(
        ApplicationError(
            "span content is not readable yet",
            type="EvalTaskSelectionDeferred",
            non_retryable=non_retryable,
        )
    )


def _budget_error() -> ActivityError:
    return _activity_error(
        ApplicationError(
            "temporary CH pressure",
            type="EvalTaskReadBudgetExceeded",
            non_retryable=False,
        )
    )


_PAUSED = {
    "task_id": "task-id",
    "created": 0,
    "requeued": 0,
    "dropped": 0,
    "inactive_status": "paused",
}
_RUNNING = {"active": True, "status": "running"}


def test_a_deferred_selection_is_deferred_like_read_pressure() -> None:
    assert _is_retryable_reconcile_budget_error(_deferred_selection())
    assert _is_selection_deferred_error(_deferred_selection())


def test_only_a_retryable_deferred_selection_counts_as_one() -> None:
    assert not _is_retryable_reconcile_budget_error(
        _deferred_selection(non_retryable=True)
    )
    assert not _is_selection_deferred_error(_deferred_selection(non_retryable=True))
    assert not _is_selection_deferred_error(_budget_error())
    assert not _is_selection_deferred_error(RuntimeError("programming error"))


def test_the_activity_and_the_workflows_name_one_deferral_type() -> None:
    from tfc.temporal.eval_tasks.activities import SELECTION_DEFERRED_TYPE
    from tfc.temporal.eval_tasks.workflows import _SELECTION_DEFERRED_TYPE

    assert SELECTION_DEFERRED_TYPE == _SELECTION_DEFERRED_TYPE
    assert _SELECTION_DEFERRED_TYPE == "EvalTaskSelectionDeferred"


@pytest.mark.asyncio
async def test_new_continuous_history_defers_a_deferred_selection(monkeypatch) -> None:
    import tfc.temporal.eval_tasks.workflows as workflows

    patch_ids: list[str] = []

    async def fail_reconcile(_task_id: str) -> None:
        raise _deferred_selection()

    def patched(patch_id: str) -> bool:
        patch_ids.append(patch_id)
        return True

    monkeypatch.setattr(workflows, "_reconcile", fail_reconcile)
    monkeypatch.setattr(workflows.workflow, "patched", patched)

    assert await _reconcile_continuous("task-id") is False
    assert patch_ids == [_CONTINUOUS_SELECTION_DEFERRAL_PATCH]


@pytest.mark.asyncio
async def test_a_deferred_selection_never_consults_the_read_budget_marker(
    monkeypatch,
) -> None:
    """A history recorded by an older workflow worker failed the task on a
    deferred selection, even with the read-budget marker recorded earlier in
    the run. Only the selection marker decides, so that history (which does
    not hold it) replays its failure."""
    import tfc.temporal.eval_tasks.workflows as workflows

    failure = _deferred_selection()
    patch_ids: list[str] = []

    async def fail_reconcile(_task_id: str) -> None:
        raise failure

    def patched(patch_id: str) -> bool:
        patch_ids.append(patch_id)
        return patch_id == _CONTINUOUS_RECONCILE_BUDGET_DEFERRAL_PATCH

    monkeypatch.setattr(workflows, "_reconcile", fail_reconcile)
    monkeypatch.setattr(workflows.workflow, "patched", patched)

    with pytest.raises(ActivityError) as captured:
        await _reconcile_continuous("task-id")
    assert captured.value is failure
    assert patch_ids == [_CONTINUOUS_SELECTION_DEFERRAL_PATCH]


@pytest.mark.asyncio
async def test_read_pressure_never_consults_the_selection_marker(monkeypatch) -> None:
    import tfc.temporal.eval_tasks.workflows as workflows

    patch_ids: list[str] = []

    async def fail_reconcile(_task_id: str) -> None:
        raise _budget_error()

    def patched(patch_id: str) -> bool:
        patch_ids.append(patch_id)
        return True

    monkeypatch.setattr(workflows, "_reconcile", fail_reconcile)
    monkeypatch.setattr(workflows.workflow, "patched", patched)

    assert await _reconcile_continuous("task-id") is False
    assert patch_ids == [_CONTINUOUS_RECONCILE_BUDGET_DEFERRAL_PATCH]


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [True, False])
async def test_a_continuous_reconcile_that_paused_the_task_claims_nothing(
    monkeypatch, recorded
) -> None:
    """New histories park (the next state check ends the run); a history
    recorded without the marker goes on as it did when it was recorded."""
    import tfc.temporal.eval_tasks.workflows as workflows

    patch_ids: list[str] = []

    async def paused_reconcile(_task_id: str) -> dict:
        return dict(_PAUSED)

    def patched(patch_id: str) -> bool:
        patch_ids.append(patch_id)
        return recorded

    monkeypatch.setattr(workflows, "_reconcile", paused_reconcile)
    monkeypatch.setattr(workflows.workflow, "patched", patched)

    assert await _reconcile_continuous("task-id") is (not recorded)
    assert patch_ids == [_CONTINUOUS_SELECTION_PAUSE_PATCH]


@pytest.mark.asyncio
async def test_an_ordinary_continuous_reconcile_consults_no_marker(monkeypatch) -> None:
    import tfc.temporal.eval_tasks.workflows as workflows

    patch_ids: list[str] = []

    async def reconcile(_task_id: str) -> dict:
        return {**_PAUSED, "created": 2, "inactive_status": None}

    def patched(patch_id: str) -> bool:
        patch_ids.append(patch_id)
        return True

    monkeypatch.setattr(workflows, "_reconcile", reconcile)
    monkeypatch.setattr(workflows.workflow, "patched", patched)

    assert await _reconcile_continuous("task-id") is True
    assert patch_ids == []


class _ContinuedAsNew(BaseException):
    pass


def _historical(monkeypatch, outcomes, *, states=(), recorded=True, suggest=False):
    """A historical workflow whose reconciles follow ``outcomes`` (an exception
    is raised, anything else returned) and whose state reads follow
    ``states``. Every step is recorded in order."""
    import tfc.temporal.eval_tasks.workflows as workflows

    events: list = []
    replies = iter(outcomes)
    state_replies = iter(states)

    async def reconcile(_task_id: str, *, first_closed: bool = False) -> dict:
        events.append(("reconcile", first_closed))
        reply = next(replies)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    async def task_state(_task_id: str) -> dict:
        events.append("state")
        return next(state_replies)

    async def sleep(_self, seconds: int) -> None:
        events.append(("sleep", seconds))

    def patched(patch_id: str) -> bool:
        events.append(("patched", patch_id))
        return recorded

    monkeypatch.setattr(workflows, "_reconcile", reconcile)
    monkeypatch.setattr(workflows, "_task_state", task_state)
    monkeypatch.setattr(HistoricalEvalTaskWorkflow, "_sleep_or_recheck", sleep)
    monkeypatch.setattr(workflows.workflow, "patched", patched)
    monkeypatch.setattr(
        workflows.workflow,
        "info",
        lambda: SimpleNamespace(is_continue_as_new_suggested=lambda: suggest),
    )
    return HistoricalEvalTaskWorkflow(), events


@pytest.mark.asyncio
async def test_a_historical_selection_waits_out_a_deferral_instead_of_failing(
    monkeypatch,
) -> None:
    done = {"task_id": "task-id", "created": 3, "requeued": 0, "dropped": 0}
    workflow, events = _historical(
        monkeypatch,
        [_deferred_selection(), _deferred_selection(), done],
        states=[_RUNNING, _RUNNING],
    )

    result = await workflow._reconcile_selected(
        EvalTaskWorkflowInput(task_id="task-id"), first_closed=False
    )

    assert result is done
    assert events == [
        ("reconcile", False),
        ("patched", _HISTORICAL_UNREADABLE_SELECTION_PATCH),
        ("sleep", 30),
        "state",
        ("reconcile", False),
        ("patched", _HISTORICAL_UNREADABLE_SELECTION_PATCH),
        ("sleep", 60),
        "state",
        ("reconcile", False),
    ]


@pytest.mark.asyncio
async def test_historical_selection_waits_double_up_to_their_cap(monkeypatch) -> None:
    done = {"task_id": "task-id", "created": 0, "requeued": 0, "dropped": 0}
    workflow, events = _historical(
        monkeypatch,
        [*(_deferred_selection() for _ in range(6)), done],
        states=[_RUNNING] * 6,
    )

    await workflow._reconcile_selected(
        EvalTaskWorkflowInput(task_id="task-id"), first_closed=False
    )

    waits = [event[1] for event in events if event[0] == "sleep"]
    assert waits == [30, 60, 120, 240, 300, 300]


@pytest.mark.asyncio
async def test_a_task_stopped_during_a_selection_wait_is_not_selected_again(
    monkeypatch,
) -> None:
    workflow, events = _historical(
        monkeypatch,
        [_deferred_selection()],
        states=[{"active": False, "status": "paused"}],
    )

    result = await workflow._reconcile_selected(
        EvalTaskWorkflowInput(task_id="task-id"), first_closed=True
    )

    assert result == {"inactive_status": "paused"}
    assert events == [
        ("reconcile", True),
        ("patched", _HISTORICAL_UNREADABLE_SELECTION_PATCH),
        ("sleep", 30),
        "state",
    ]


@pytest.mark.asyncio
async def test_legacy_historical_history_keeps_failing_on_a_deferral(
    monkeypatch,
) -> None:
    failure = _deferred_selection()
    workflow, events = _historical(monkeypatch, [failure], recorded=False)

    with pytest.raises(ActivityError) as captured:
        await workflow._reconcile_selected(
            EvalTaskWorkflowInput(task_id="task-id"), first_closed=False
        )

    assert captured.value is failure
    assert events == [
        ("reconcile", False),
        ("patched", _HISTORICAL_UNREADABLE_SELECTION_PATCH),
    ]


@pytest.mark.asyncio
async def test_other_historical_reconcile_failures_consult_no_marker(
    monkeypatch,
) -> None:
    failure = _budget_error()
    workflow, events = _historical(monkeypatch, [failure])

    with pytest.raises(ActivityError) as captured:
        await workflow._reconcile_selected(
            EvalTaskWorkflowInput(task_id="task-id"), first_closed=False
        )

    assert captured.value is failure
    assert events == [("reconcile", False)]


@pytest.mark.asyncio
async def test_a_long_historical_wait_continues_as_new_and_selects_again(
    monkeypatch,
) -> None:
    import tfc.temporal.eval_tasks.workflows as workflows

    continued: list[EvalTaskWorkflowInput] = []

    def continue_as_new(arg: EvalTaskWorkflowInput) -> None:
        continued.append(arg)
        raise _ContinuedAsNew()

    monkeypatch.setattr(workflows.workflow, "continue_as_new", continue_as_new)
    workflow, _events = _historical(
        monkeypatch, [_deferred_selection()], states=[_RUNNING], suggest=True
    )
    workflow._lost.update({"entry-b", "entry-a"})

    with pytest.raises(_ContinuedAsNew):
        await workflow._reconcile_selected(
            EvalTaskWorkflowInput(
                task_id="task-id",
                batch_size=7,
                max_concurrent=3,
                heartbeat_s=60,
                run_entry_timeout_s=300,
                workflow_confirmed_stopped=True,
            ),
            first_closed=False,
        )

    [next_run] = continued
    assert next_run.task_id == "task-id"
    assert next_run.already_reconciled is False
    assert next_run.workflow_confirmed_stopped is False
    assert next_run.batch_size == 7
    assert next_run.max_concurrent == 3
    assert next_run.heartbeat_s == 60
    assert next_run.run_entry_timeout_s == 300
    assert next_run.lost_entry_ids == ["entry-a", "entry-b"]


@pytest.mark.asyncio
async def test_a_historical_run_whose_selection_paused_the_task_stops_unreaped(
    monkeypatch,
) -> None:
    import tfc.temporal.eval_tasks.workflows as workflows
    from tfc.temporal.eval_tasks.types import WF_STATUS_PAUSED

    workflow, events = _historical(monkeypatch, [dict(_PAUSED)])

    async def record_async(name: str) -> None:
        events.append(name)

    async def mark_running(_task_id: str) -> dict:
        events.append("mark")
        return {"task_id": "task-id", "changed": True, "status": "running"}

    monkeypatch.setattr(
        workflows, "_apply_labels", lambda _task_id: record_async("labels")
    )
    monkeypatch.setattr(
        workflows, "_set_status", lambda status: events.append(("status", status))
    )
    monkeypatch.setattr(workflows, "_mark_running", mark_running)
    monkeypatch.setattr(
        workflows, "_reap", lambda _task_id, **_kwargs: record_async("reap")
    )

    out = await workflow._run(EvalTaskWorkflowInput(task_id="task-id"))

    assert out.status == WF_STATUS_PAUSED
    assert events == [
        "labels",
        ("status", "running"),
        "mark",
        ("reconcile", False),
        ("patched", _HISTORICAL_UNREADABLE_SELECTION_PATCH),
        ("status", "paused"),
    ]


def test_unreadable_selection_markers_are_pinned() -> None:
    """The markers decide between waiting, stopping and failing, so a renamed
    marker is a new workflow change, not an edit."""
    assert (
        _HISTORICAL_UNREADABLE_SELECTION_PATCH
        == "historical-eval-unreadable-selection-v1"
    )
    assert (
        _CONTINUOUS_SELECTION_PAUSE_PATCH
        == "continuous-eval-unreadable-selection-pause-v1"
    )
    assert (
        _CONTINUOUS_SELECTION_DEFERRAL_PATCH == "continuous-eval-selection-deferral-v1"
    )
    # The read-budget marker predates the selection deferral and keeps its
    # name; the deferral never reuses it.
    assert (
        _CONTINUOUS_RECONCILE_BUDGET_DEFERRAL_PATCH
        == "continuous-eval-reconcile-budget-deferral-v1"
    )
    markers = {
        _CONTINUOUS_RECONCILE_BUDGET_DEFERRAL_PATCH,
        _CONTINUOUS_SELECTION_DEFERRAL_PATCH,
        _CONTINUOUS_SELECTION_PAUSE_PATCH,
        _HISTORICAL_UNREADABLE_SELECTION_PATCH,
    }
    assert len(markers) == 4
