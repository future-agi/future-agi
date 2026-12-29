"""Unit tests for the eval-task activity sync helpers — the testable core that
each ``@activity.defn`` wrapper delegates to. They reload by id and call the
PR4/5 services; CH-backed reconcile is mocked (materialize is covered in PR4)."""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.observation_span import EvalEntryStatus, EvalLogger


@pytest.mark.asyncio
async def test_exact_selection_budget_error_is_retryable(monkeypatch):
    from temporalio.exceptions import ApplicationError

    import tfc.temporal.eval_tasks.activities as activities
    from tfc.temporal.eval_tasks.types import ReconcileActivityInput
    from tracer.selectors.eval_tasks.row_resolver import EvalTaskReadBudgetExceeded

    class NoopHeartbeater:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    def fake_sync_to_async(function, **_kwargs):
        async def invoke(*args, **kwargs):
            return function(*args, **kwargs)

        return invoke

    def reject(_task_id):
        raise EvalTaskReadBudgetExceeded(
            "Evaluation task row selection exceeded its read budget. "
            "Narrow the time range and retry."
        )

    monkeypatch.setattr(activities, "Heartbeater", NoopHeartbeater)
    monkeypatch.setattr(activities, "otel_sync_to_async", fake_sync_to_async)
    monkeypatch.setattr(activities, "_reconcile_sync", reject)

    with pytest.raises(ApplicationError) as captured:
        await activities.reconcile_eval_task_activity(
            ReconcileActivityInput(task_id="task-id")
        )

    assert captured.value.non_retryable is False
    assert captured.value.type == "EvalTaskReadBudgetExceeded"
    assert "Narrow the time range" in str(captured.value)


def _busy_lease_env(monkeypatch, outcomes, *, lease_seconds=60):
    """Drive reconcile_eval_task_activity through a scripted lease sequence."""
    import tfc.temporal.eval_tasks.activities as activities
    import tracer.services.eval_tasks.sampling.service as sampling_service
    from tracer.services.eval_tasks.sampling.errors import SamplingReconcileBusy

    class NoopHeartbeater:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    def fake_sync_to_async(function, **_kwargs):
        async def invoke(*args, **kwargs):
            return function(*args, **kwargs)

        return invoke

    clock = {"now": 1000.0}
    calls = []

    async def fake_sleep(seconds):
        clock["now"] += seconds

    def reconcile(task_id):
        calls.append(clock["now"])
        if outcomes(len(calls), clock["now"]):
            raise SamplingReconcileBusy(
                "Another sampling reconcile is running for this task. Retry later."
            )
        return {"task_id": task_id, "created": 1, "requeued": 0, "dropped": 0}

    monkeypatch.setattr(activities, "Heartbeater", NoopHeartbeater)
    monkeypatch.setattr(activities, "otel_sync_to_async", fake_sync_to_async)
    monkeypatch.setattr(activities, "_reconcile_sync", reconcile)
    monkeypatch.setattr(activities, "_busy_wait", fake_sleep)
    monkeypatch.setattr(activities, "_busy_clock", lambda: clock["now"])
    monkeypatch.setattr(
        sampling_service,
        "reconcile_lease_duration",
        lambda: timedelta(seconds=lease_seconds),
    )
    return activities, calls, clock


@pytest.mark.asyncio
async def test_stale_busy_lease_is_waited_out_not_failed(monkeypatch):
    # A killed worker's lease expires 45 s later: the activity must keep
    # trying inside its own attempt instead of exhausting the retry budget.
    from tfc.temporal.eval_tasks.types import ReconcileActivityInput

    activities, calls, clock = _busy_lease_env(
        monkeypatch, lambda _n, now: now < 1045.0, lease_seconds=60
    )
    out = await activities.reconcile_eval_task_activity(
        ReconcileActivityInput(task_id="task-id")
    )
    assert out.created == 1
    assert len(calls) > 1
    assert clock["now"] >= 1045.0


@pytest.mark.asyncio
async def test_live_renewed_lease_still_reports_retryable_busy(monkeypatch):
    # Still held after a full lease period plus margin: a live reconcile owns
    # it, so report the existing retryable busy error rather than waiting on.
    from temporalio.exceptions import ApplicationError

    from tfc.temporal.eval_tasks.types import ReconcileActivityInput

    activities, calls, clock = _busy_lease_env(
        monkeypatch, lambda _n, _now: True, lease_seconds=60
    )
    with pytest.raises(ApplicationError) as captured:
        await activities.reconcile_eval_task_activity(
            ReconcileActivityInput(task_id="task-id")
        )
    assert captured.value.non_retryable is False
    assert captured.value.type == "EvalTaskReadBudgetExceeded"
    assert clock["now"] >= 1000.0 + 60 + activities._BUSY_LEASE_MARGIN_SECONDS
    assert len(calls) > 2


@pytest.mark.asyncio
async def test_deterministic_selection_rejection_is_non_retryable(monkeypatch):
    from temporalio.exceptions import ApplicationError

    import tfc.temporal.eval_tasks.activities as activities
    from tfc.temporal.eval_tasks.types import ReconcileActivityInput
    from tracer.selectors.eval_tasks.row_resolver import EvalTaskSelectionRejected

    class NoopHeartbeater:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    def fake_sync_to_async(function, **_kwargs):
        async def invoke(*args, **kwargs):
            return function(*args, **kwargs)

        return invoke

    def reject(_task_id):
        raise EvalTaskSelectionRejected(
            "Evaluation task row selection contains a filter that cannot be "
            "resolved safely. Update the filters and retry."
        )

    monkeypatch.setattr(activities, "Heartbeater", NoopHeartbeater)
    monkeypatch.setattr(activities, "otel_sync_to_async", fake_sync_to_async)
    monkeypatch.setattr(activities, "_reconcile_sync", reject)

    with pytest.raises(ApplicationError) as captured:
        await activities.reconcile_eval_task_activity(
            ReconcileActivityInput(task_id="task-id")
        )

    assert captured.value.non_retryable is True
    assert captured.value.type == "EvalTaskSelectionRejected"
    assert "cannot be resolved safely" in str(captured.value)


def _refused_selection(monkeypatch, error):
    """Drive reconcile_eval_task_activity through a row selection that raises
    ``error``; the pause it may ask for is recorded, not written."""
    import tfc.temporal.eval_tasks.activities as activities

    class NoopHeartbeater:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    def fake_sync_to_async(function, **_kwargs):
        async def invoke(*args, **kwargs):
            return function(*args, **kwargs)

        return invoke

    def refuse(_task_id):
        raise error

    paused = []

    def pause(task_id, code):
        paused.append((task_id, code))
        return {
            "task_id": task_id,
            "created": 0,
            "requeued": 0,
            "dropped": 0,
            "inactive_status": "paused",
        }

    monkeypatch.setattr(activities, "Heartbeater", NoopHeartbeater)
    monkeypatch.setattr(activities, "otel_sync_to_async", fake_sync_to_async)
    monkeypatch.setattr(activities, "_reconcile_sync", refuse)
    monkeypatch.setattr(activities, "_pause_unreadable_selection_sync", pause)
    return activities, paused


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    [
        "kill_switch",
        "items_not_yet_visible",
        "logical_content_not_yet_visible",
        "items_query_failed",
        "read_state_probe_failed",
    ],
)
async def test_temporary_trajectory_refusal_defers_the_selection(monkeypatch, code):
    """Replica lag, the read kill switch or a failed items read: retried by
    the activity, then waited out by the workflow, never a task failure."""
    from temporalio.exceptions import ApplicationError

    from tfc.temporal.eval_tasks.types import ReconcileActivityInput
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
    )

    activities, paused = _refused_selection(
        monkeypatch, TrajectoryHydrationUnavailable(code)
    )

    with pytest.raises(ApplicationError) as captured:
        await activities.reconcile_eval_task_activity(
            ReconcileActivityInput(task_id="task-id")
        )

    assert captured.value.type == "EvalTaskSelectionDeferred"
    assert captured.value.type == activities.SELECTION_DEFERRED_TYPE
    assert captured.value.non_retryable is False
    assert code in str(captured.value)
    assert paused == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    [
        "logical_attribute_unsupported:sampling",
        "logical_session_message_unsupported",
        "logical_content_unavailable",
        "items_query_row_cap",
    ],
)
async def test_permanent_trajectory_refusal_pauses_instead_of_failing(
    monkeypatch, code
):
    """A selection that can never be read exactly pauses the task with its
    reason and returns a result: no non-retryable failure reaches the
    workflow's fail path."""
    from tfc.temporal.eval_tasks.types import ReconcileActivityInput
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
    )

    activities, paused = _refused_selection(
        monkeypatch, TrajectoryHydrationUnavailable(code)
    )

    out = await activities.reconcile_eval_task_activity(
        ReconcileActivityInput(task_id="task-id")
    )

    assert paused == [("task-id", code)]
    assert out.inactive_status == "paused"
    assert (out.created, out.requeued, out.dropped) == (0, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("state,deferred", [("ready", False), ("killed", True)])
async def test_content_gone_pauses_unless_the_kill_switch_hides_it(
    monkeypatch, state, deferred
):
    """Content that is gone does not come back, so that selection pauses;
    content the kill switch hides comes back when the switch is lifted, so
    that selection waits."""
    from temporalio.exceptions import ApplicationError

    from tfc.temporal.eval_tasks.types import ReconcileActivityInput
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryContentUnavailable,
        TrajectoryReadState,
        pinned_read_state,
    )

    activities, paused = _refused_selection(
        monkeypatch, TrajectoryContentUnavailable(surface="span_activity")
    )

    with pinned_read_state(TrajectoryReadState(state)):
        if deferred:
            with pytest.raises(ApplicationError) as captured:
                await activities.reconcile_eval_task_activity(
                    ReconcileActivityInput(task_id="task-id")
                )
            assert captured.value.type == "EvalTaskSelectionDeferred"
            assert captured.value.non_retryable is False
            assert paused == []
        else:
            out = await activities.reconcile_eval_task_activity(
                ReconcileActivityInput(task_id="task-id")
            )
            assert out.inactive_status == "paused"
            assert paused == [("task-id", "content_unavailable")]


@pytest.mark.asyncio
async def test_content_hidden_by_a_kill_switch_lifted_since_still_waits(monkeypatch):
    """The selection read its content while the kill switch was on and was
    refused; the switch is lifted before the refusal is classified. The state
    the selection used decides, so the task waits (the next selection reads
    the content) instead of pausing until someone resumes it."""
    from temporalio.exceptions import ApplicationError

    import tracer.services.clickhouse.v2.trajectory_hydration as hydration
    from tfc.temporal.eval_tasks.types import ReconcileActivityInput

    switch = {"on": True}
    ready = hydration.TrajectoryReadState.READY
    monkeypatch.setattr(hydration, "_base_read_state", lambda _probe: ready)
    monkeypatch.setattr(hydration, "_kill_switch", lambda: switch["on"])

    def refuse_under_the_switch(_task_id):
        killed = hydration.TrajectoryReadState.KILLED
        assert hydration.trajectory_read_state() is killed
        switch["on"] = False
        # The rest of the selection keeps the state it started with.
        assert hydration.trajectory_read_state() is killed
        raise hydration.TrajectoryContentUnavailable(surface="span_activity")

    activities, paused = _refused_selection(monkeypatch, RuntimeError("unused"))
    monkeypatch.setattr(activities, "_reconcile_sync", refuse_under_the_switch)

    with pytest.raises(ApplicationError) as captured:
        await activities.reconcile_eval_task_activity(
            ReconcileActivityInput(task_id="task-id")
        )

    assert captured.value.type == "EvalTaskSelectionDeferred"
    assert captured.value.non_retryable is False
    assert paused == []
    # A state read now is READY: deciding by it would have paused the task.
    assert hydration.trajectory_read_state() is hydration.TrajectoryReadState.READY


@pytest.mark.asyncio
async def test_the_selection_state_is_kept_across_the_selection_thread(monkeypatch):
    """The selection runs in a worker thread (``otel_sync_to_async``), not in
    the activity's own: the state it reads there is still the state its
    refusal is classified by."""
    import threading

    from temporalio.exceptions import ApplicationError

    import tfc.temporal.eval_tasks.activities as activities
    import tracer.services.clickhouse.v2.trajectory_hydration as hydration
    from tfc.temporal.eval_tasks.types import ReconcileActivityInput

    real_sync_to_async = activities.otel_sync_to_async
    switch = {"on": True}
    threads = []
    ready = hydration.TrajectoryReadState.READY
    monkeypatch.setattr(hydration, "_base_read_state", lambda _probe: ready)
    monkeypatch.setattr(hydration, "_kill_switch", lambda: switch["on"])

    def refuse_under_the_switch(_task_id):
        threads.append(threading.get_ident())
        killed = hydration.TrajectoryReadState.KILLED
        assert hydration.trajectory_read_state() is killed
        switch["on"] = False
        raise hydration.TrajectoryContentUnavailable(surface="span_activity")

    activities, paused = _refused_selection(monkeypatch, RuntimeError("unused"))
    monkeypatch.setattr(activities, "otel_sync_to_async", real_sync_to_async)
    monkeypatch.setattr(activities, "_reconcile_sync", refuse_under_the_switch)

    with pytest.raises(ApplicationError) as captured:
        await activities.reconcile_eval_task_activity(
            ReconcileActivityInput(task_id="task-id")
        )

    assert threads and threads[0] != threading.get_ident()
    assert captured.value.type == "EvalTaskSelectionDeferred"
    assert paused == []


@pytest.mark.parametrize(
    ("selection_state", "current_state", "retryable"),
    [
        ("killed", "ready", True),
        ("ready", "killed", False),
        (None, "killed", True),
        (None, "ready", False),
    ],
)
def test_content_gone_is_classified_by_the_state_its_selection_used(
    selection_state, current_state, retryable
):
    """Only a selection that read no state is decided by the state now."""
    import tfc.temporal.eval_tasks.activities as activities
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryContentUnavailable,
        TrajectoryReadState,
        pinned_read_state,
    )

    used = None if selection_state is None else TrajectoryReadState(selection_state)
    with pinned_read_state(TrajectoryReadState(current_state)):
        assert (
            activities._selection_refusal_retryable(
                TrajectoryContentUnavailable(surface="span_activity"), used
            )
            is retryable
        )


@pytest.mark.asyncio
async def test_an_untyped_logical_content_marker_is_classified(monkeypatch):
    """A ClickHouse statement failed by a logical-content marker that reached
    the activity untyped is read by its marker: not yet visible waits."""
    from temporalio.exceptions import ApplicationError

    from tfc.temporal.eval_tasks.types import ReconcileActivityInput

    class _ServerError(Exception):
        code = 395

    activities, paused = _refused_selection(
        monkeypatch,
        _ServerError(
            "Code: 395. DB::Exception: TRAJECTORY_LOGICAL_CONTENT_NOT_YET_VISIBLE: "
            "while executing function throwIf"
        ),
    )

    with pytest.raises(ApplicationError) as captured:
        await activities.reconcile_eval_task_activity(
            ReconcileActivityInput(task_id="task-id")
        )

    assert captured.value.type == "EvalTaskSelectionDeferred"
    assert "logical_content_not_yet_visible" in str(captured.value)
    assert paused == []


@pytest.mark.asyncio
async def test_other_selection_errors_are_not_reclassified(monkeypatch):
    from tfc.temporal.eval_tasks.types import ReconcileActivityInput

    activities, paused = _refused_selection(monkeypatch, RuntimeError("boom"))

    with pytest.raises(RuntimeError, match="boom"):
        await activities.reconcile_eval_task_activity(
            ReconcileActivityInput(task_id="task-id")
        )
    assert paused == []


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestPauseUnreadableSelectionSync:
    def test_an_active_task_is_paused_once_with_its_reason(
        self, monkeypatch, eval_task
    ):
        import tfc.temporal.eval_tasks.activities as act

        monkeypatch.setattr(act, "close_old_connections", lambda: None)
        EvalTask.objects.filter(id=eval_task.id).update(status=EvalTaskStatus.RUNNING)

        out = act._pause_unreadable_selection_sync(
            str(eval_task.id), "logical_session_message_unsupported"
        )

        task = EvalTask.objects.get(id=eval_task.id)
        assert out["inactive_status"] == EvalTaskStatus.PAUSED
        assert task.status == EvalTaskStatus.PAUSED
        [reason] = task.failed_spans
        assert "logical_session_message_unsupported" in reason["error"]
        assert reason["observation_span_id"] is None

        # Resumed, then refused the same way: the reason is not repeated.
        EvalTask.objects.filter(id=eval_task.id).update(status=EvalTaskStatus.RUNNING)
        act._pause_unreadable_selection_sync(
            str(eval_task.id), "logical_session_message_unsupported"
        )
        task = EvalTask.objects.get(id=eval_task.id)
        assert task.status == EvalTaskStatus.PAUSED
        assert task.failed_spans == [reason]

    def test_an_inactive_task_keeps_its_status(self, monkeypatch, eval_task):
        import tfc.temporal.eval_tasks.activities as act

        monkeypatch.setattr(act, "close_old_connections", lambda: None)
        EvalTask.objects.filter(id=eval_task.id).update(status=EvalTaskStatus.FAILED)

        out = act._pause_unreadable_selection_sync(
            str(eval_task.id), "logical_session_message_unsupported"
        )

        task = EvalTask.objects.get(id=eval_task.id)
        assert out["inactive_status"] == EvalTaskStatus.FAILED
        assert task.status == EvalTaskStatus.FAILED
        assert not task.failed_spans


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestReconcileActivitySync:
    def test_delegates_to_service_and_maps_counts(self, monkeypatch, eval_task):
        from tracer.services.eval_tasks.reconciler import ReconcileResult

        captured = {}

        def _fake(task):
            captured["task_id"] = str(task.id)
            return ReconcileResult(created=3, requeued=1, dropped=2)

        monkeypatch.setattr("tracer.services.eval_tasks.reconciler.reconcile", _fake)
        from tfc.temporal.eval_tasks.activities import _reconcile_sync

        out = _reconcile_sync(str(eval_task.id))
        assert captured["task_id"] == str(eval_task.id)
        assert out == {
            "task_id": str(eval_task.id),
            "created": 3,
            "requeued": 1,
            "dropped": 2,
        }


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestClaimBatchActivitySync:
    def test_returns_ids_and_marks_running(self, eval_task, make_pending_entries):
        make_pending_entries(eval_task, 4)
        from tfc.temporal.eval_tasks.activities import _claim_batch_sync

        out = _claim_batch_sync(str(eval_task.id), 3)
        assert len(out["entry_ids"]) == 3
        assert (
            EvalLogger.objects.filter(
                eval_task_id=str(eval_task.id), status=EvalEntryStatus.RUNNING
            ).count()
            == 3
        )

    def test_empty_when_no_pending(self, eval_task):
        from tfc.temporal.eval_tasks.activities import _claim_batch_sync

        assert _claim_batch_sync(str(eval_task.id), 5) == {"entry_ids": []}


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestRunEntryActivitySync:
    def test_delegates_and_returns_status(
        self, monkeypatch, eval_task, make_pending_entries
    ):
        [entry] = make_pending_entries(eval_task, 1)
        seen = {}

        def _fake(e):
            seen["id"] = str(e.id)
            return EvalEntryStatus.COMPLETED

        monkeypatch.setattr("tracer.services.eval_tasks.run_entry.run_entry", _fake)
        from tfc.temporal.eval_tasks.activities import _run_entry_sync

        out = _run_entry_sync(str(entry.id))
        assert seen["id"] == str(entry.id)
        # ``task_id`` rides along so the activity wrapper can log which task a
        # run belonged to without naming the entry in a log line.
        assert out == {
            "entry_id": str(entry.id),
            "task_id": str(eval_task.id),
            "status": EvalEntryStatus.COMPLETED,
        }

    def test_deleted_when_entry_gone(self, eval_task, make_pending_entries):
        [entry] = make_pending_entries(eval_task, 1)
        entry.delete()  # soft-delete
        from tfc.temporal.eval_tasks.activities import _run_entry_sync

        assert _run_entry_sync(str(entry.id))["status"] == "deleted"


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestFailEntryActivitySync:
    """The fail activity is the last write of a run that could not finish.

    It is handed an entry id and nothing else, so the only claim it can fence
    on is the one its own read saw. That closes exactly one window -- between
    that read and its write -- and nothing else covered it: deleting the
    ``epoch=`` argument left every module in this change green.
    """

    @staticmethod
    def _running_entry(eval_task, make_pending_entries):
        [entry] = make_pending_entries(eval_task, 1, status=EvalEntryStatus.RUNNING)
        return entry

    def test_a_run_that_exhausted_its_retries_is_errored_once(
        self, monkeypatch, eval_task, make_pending_entries
    ):
        import tfc.temporal.eval_tasks.activities as act

        entry = self._running_entry(eval_task, make_pending_entries)
        monkeypatch.setattr(act, "close_old_connections", lambda: None)

        out = act._fail_entry_sync(str(entry.id))

        entry.refresh_from_db()
        assert out == {"entry_id": str(entry.id), "status": EvalEntryStatus.ERRORED}
        assert entry.status == EvalEntryStatus.ERRORED
        assert entry.error_message == "run_entry activity failed after retries"

    def test_a_claim_that_moved_under_the_read_refuses_the_write_and_says_so(
        self, monkeypatch, eval_task, make_pending_entries
    ):
        """The write is fenced on the stamp the read saw, so a claim that moved
        in between -- the row re-stamped by a run that started, or retired and
        re-taken -- keeps its own state instead of being stamped ERRORED under
        a message describing somebody else's run. The activity has to report
        that it wrote nothing, or the workflow records a terminal outcome the
        entry table never took.

        The concurrent re-stamp is driven from ``resolved_config_hash``, which
        runs between the read and the write on the real path.
        """
        import tfc.temporal.eval_tasks.activities as act
        import tracer.services.eval_tasks.config_hash as config_hash_module

        entry = self._running_entry(eval_task, make_pending_entries)
        monkeypatch.setattr(act, "close_old_connections", lambda: None)
        moved_to = timezone.now() + timedelta(seconds=1)
        real_hash = config_hash_module.resolved_config_hash

        def _restamp_then_hash(config):
            EvalLogger.objects.filter(id=entry.id).update(updated_at=moved_to)
            return real_hash(config)

        monkeypatch.setattr(
            config_hash_module, "resolved_config_hash", _restamp_then_hash
        )

        out = act._fail_entry_sync(str(entry.id))

        entry.refresh_from_db()
        assert out == {"entry_id": str(entry.id), "status": "noop"}
        assert entry.status == EvalEntryStatus.RUNNING
        assert entry.error_message != "run_entry activity failed after retries"


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestReapActivitySync:
    def test_requeues_stale_running(self, eval_task, make_pending_entries):
        from tracer.services.eval_tasks.reaper import MIN_STALE_RUNNING_SECONDS

        entries = make_pending_entries(eval_task, 2, status=EvalEntryStatus.RUNNING)
        old = timezone.now() - timedelta(seconds=MIN_STALE_RUNNING_SECONDS + 60)
        EvalLogger.objects.filter(id__in=[e.id for e in entries]).update(
            updated_at=old, attempts=0
        )
        from tfc.temporal.eval_tasks.activities import _reap_sync

        out = _reap_sync(str(eval_task.id), 600, 3)
        assert out == {
            "requeued": 2,
            "failed": 0,
            "older_than_seconds": MIN_STALE_RUNNING_SECONDS,
        }
        assert (
            EvalLogger.objects.filter(
                eval_task_id=str(eval_task.id), status=EvalEntryStatus.PENDING
            ).count()
            == 2
        )

    def test_a_reap_that_cannot_see_the_workflow_waits_out_the_run(
        self, eval_task, make_pending_entries
    ):
        """A reap with no evidence about the workflow applies the floor.

        ``ReapInput``'s own default is 600 s, well inside the window an
        activity of a since-closed execution can still be running on a worker.
        Requeueing there re-claims an entry whose run is still executing: the
        evaluation is paid for twice, one of the row's three reclaims is spent,
        and the first run's result is refused by the fence. This is the branch
        a starter whose describe could not answer lands in.
        """
        from tfc.temporal.eval_tasks.activities import _reap_sync
        from tfc.temporal.eval_tasks.types import ReapInput
        from tracer.services.eval_tasks.reaper import MIN_STALE_RUNNING_SECONDS

        asked = ReapInput(task_id=str(eval_task.id)).older_than_seconds
        in_flight = make_pending_entries(eval_task, 1, status=EvalEntryStatus.RUNNING)[
            0
        ]
        abandoned = make_pending_entries(eval_task, 1, status=EvalEntryStatus.RUNNING)[
            0
        ]
        EvalLogger.objects.filter(id=in_flight.id).update(
            updated_at=timezone.now() - timedelta(seconds=1_000), attempts=0
        )
        EvalLogger.objects.filter(id=abandoned.id).update(
            updated_at=timezone.now()
            - timedelta(seconds=MIN_STALE_RUNNING_SECONDS + 60),
            attempts=0,
        )

        out = _reap_sync(str(eval_task.id), asked, 3)

        assert asked == 600
        in_flight.refresh_from_db()
        abandoned.refresh_from_db()
        assert (in_flight.status, in_flight.attempts) == (
            EvalEntryStatus.RUNNING,
            0,
        )
        assert (out["requeued"], out["failed"]) == (1, 0)
        assert abandoned.status == EvalEntryStatus.PENDING
        assert out["older_than_seconds"] == MIN_STALE_RUNNING_SECONDS

    def test_a_restart_that_knows_the_workflow_is_dead_reclaims_at_once(
        self, eval_task, make_pending_entries
    ):
        """The other branch, and the one Resume depends on.

        The starter described the task's workflow id in the moment before this
        execution began and the server said nothing owned it, so no dispatcher
        can take the entries this reap requeues, and ``ReapInput``'s 600 s is
        honoured as asked. Without this the same entry waits ninety minutes: a
        Resume inside that window reclaims nothing, claims nothing, refuses to
        finalize and drives the task straight back to FAILED in seconds.

        What the describe does not rule out is an abandoned evaluation thread
        from the dead execution. Its write is refused by the claim-epoch fence,
        so the row stays correct; the residue is a duplicated evaluation spend,
        which closes with the run-entry thread-leak follow-up.
        """
        from tfc.temporal.eval_tasks.activities import _reap_sync
        from tfc.temporal.eval_tasks.types import ReapInput
        from tracer.services.eval_tasks.reaper import MIN_STALE_RUNNING_SECONDS

        asked = ReapInput(task_id=str(eval_task.id)).older_than_seconds
        stranded = make_pending_entries(eval_task, 1, status=EvalEntryStatus.RUNNING)[0]
        fresh = make_pending_entries(eval_task, 1, status=EvalEntryStatus.RUNNING)[0]
        EvalLogger.objects.filter(id=stranded.id).update(
            updated_at=timezone.now() - timedelta(seconds=asked + 60), attempts=0
        )
        EvalLogger.objects.filter(id=fresh.id).update(
            updated_at=timezone.now() - timedelta(seconds=30), attempts=0
        )

        out = _reap_sync(str(eval_task.id), asked, 3, True)

        stranded.refresh_from_db()
        fresh.refresh_from_db()
        assert asked == 600
        assert out["older_than_seconds"] == asked < MIN_STALE_RUNNING_SECONDS
        assert (out["requeued"], out["failed"]) == (1, 0)
        assert stranded.status == EvalEntryStatus.PENDING
        # Still inside the requested threshold: the waiver lowers the floor, it
        # does not make the reap indiscriminate.
        assert fresh.status == EvalEntryStatus.RUNNING

    def test_a_periodic_reap_takes_only_the_runs_own_stale_rows(
        self, eval_task, make_pending_entries
    ):
        """A live run's periodic reap waives the floor only for rows stamped
        since the run started. A row from before the start may belong to an
        execution that left an activity queued, and a Recalculate replacement
        is evaluated inside the user's request: both keep the floor. Without
        the run's start, nothing is waived."""
        from tfc.temporal.eval_tasks.activities import _reap_sync
        from tfc.temporal.eval_tasks.types import ReapInput
        from tracer.models.observation_span import EvalRecalculation
        from tracer.services.eval_tasks.reaper import MIN_STALE_RUNNING_SECONDS

        task_id = str(eval_task.id)
        asked = ReapInput(task_id=task_id).older_than_seconds
        now = timezone.now()
        run_started = now - timedelta(seconds=asked + 300)
        inherited, own, recalculating, previous = make_pending_entries(
            eval_task, 4, status=EvalEntryStatus.RUNNING
        )
        # Stamped before this run started, 1,000 s ago: under the floor.
        EvalLogger.objects.filter(id=inherited.id).update(
            updated_at=run_started - timedelta(seconds=100), attempts=0
        )
        EvalLogger.objects.filter(id__in=[own.id, recalculating.id]).update(
            updated_at=now - timedelta(seconds=asked + 60), attempts=0
        )
        EvalLogger.objects.filter(id=previous.id).update(
            status=EvalEntryStatus.COMPLETED
        )
        EvalRecalculation.objects.create(
            replacement=recalculating,
            previous=previous,
            eval_task_id=task_id,
            started_at=now - timedelta(seconds=asked + 60),
        )

        def statuses():
            return dict(
                EvalLogger.objects.filter(
                    id__in=[inherited.id, own.id, recalculating.id]
                ).values_list("id", "status")
            )

        blind = _reap_sync(task_id, asked, 3, no_dispatch_in_flight=True)
        assert (blind["requeued"], blind["failed"]) == (0, 0)
        assert "own_claims_older_than_seconds" not in blind

        out = _reap_sync(
            task_id,
            asked,
            3,
            no_dispatch_in_flight=True,
            own_claims_since=run_started.isoformat(),
        )

        assert (out["requeued"], out["failed"]) == (1, 0)
        assert out["older_than_seconds"] == MIN_STALE_RUNNING_SECONDS
        assert out["own_claims_older_than_seconds"] == asked
        assert statuses() == {
            inherited.id: EvalEntryStatus.RUNNING,
            own.id: EvalEntryStatus.PENDING,
            recalculating.id: EvalEntryStatus.RUNNING,
        }


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestTaskStateActivitySync:
    def test_active_with_undrained_work(self, eval_task, make_pending_entries):
        make_pending_entries(eval_task, 1)
        from tfc.temporal.eval_tasks.activities import _get_task_state_sync

        out = _get_task_state_sync(str(eval_task.id))
        assert out["active"] is True
        assert out["has_undrained_work"] is True

    def test_paused_is_inactive(self, eval_task):
        eval_task.status = EvalTaskStatus.PAUSED
        eval_task.save(update_fields=["status"])
        from tfc.temporal.eval_tasks.activities import _get_task_state_sync

        assert _get_task_state_sync(str(eval_task.id))["active"] is False


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestWorkflowLabelsActivitySync:
    def test_returns_sa_values_and_memo_context(self, eval_task):
        from tfc.temporal.eval_tasks.activities import _get_workflow_labels_sync

        out = _get_workflow_labels_sync(str(eval_task.id))
        assert out["project_id"] == str(eval_task.project_id)
        assert out["org_id"] == str(eval_task.project.organization_id)
        assert out["run_type"] == "historical"
        assert out["task_name"] == "WF Task"
        assert out["project_name"] == "WF Test Project"
        assert out["org_name"]  # org has a name
        assert "evals=1" in out["config_summary"]
        assert "row_type=spans" in out["config_summary"]


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestRequeueEntriesActivitySync:
    def test_running_entries_reset_to_pending(self, eval_task, make_pending_entries):
        entries = make_pending_entries(eval_task, 3, status=EvalEntryStatus.RUNNING)
        ids = [str(e.id) for e in entries]
        from tfc.temporal.eval_tasks.activities import _requeue_entries_sync

        out = _requeue_entries_sync(str(eval_task.id), ids)
        assert out == {"requeued": 3}
        assert (
            EvalLogger.objects.filter(
                eval_task_id=str(eval_task.id), status=EvalEntryStatus.PENDING
            ).count()
            == 3
        )

    def test_completed_entries_left_untouched(self, eval_task, make_pending_entries):
        # An entry that finished between the skip and the requeue must not be
        # dragged back to pending — only still-running ones are reset.
        [done] = make_pending_entries(eval_task, 1, status=EvalEntryStatus.COMPLETED)
        [running] = make_pending_entries(eval_task, 1, status=EvalEntryStatus.RUNNING)
        from tfc.temporal.eval_tasks.activities import _requeue_entries_sync

        out = _requeue_entries_sync(str(eval_task.id), [str(done.id), str(running.id)])
        assert out == {"requeued": 1}
        done.refresh_from_db()
        running.refresh_from_db()
        assert done.status == EvalEntryStatus.COMPLETED
        assert running.status == EvalEntryStatus.PENDING


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestSetStatusActivitySync:
    def test_guarded_flip_pending_to_running_stamps_start_time(self, eval_task):
        from tfc.temporal.eval_tasks.activities import _set_task_status_sync

        assert eval_task.status == EvalTaskStatus.PENDING
        out = _set_task_status_sync(
            str(eval_task.id),
            EvalTaskStatus.RUNNING,
            expected_status=EvalTaskStatus.PENDING,
        )

        assert out["changed"] is True
        assert out["status"] == EvalTaskStatus.RUNNING
        refreshed = EvalTask.objects.get(id=eval_task.id)
        assert refreshed.status == EvalTaskStatus.RUNNING
        assert refreshed.start_time is not None

    def test_guard_noop_when_status_mismatch(self, eval_task):
        eval_task.status = EvalTaskStatus.RUNNING
        eval_task.save(update_fields=["status"])
        from tfc.temporal.eval_tasks.activities import _set_task_status_sync

        out = _set_task_status_sync(
            str(eval_task.id),
            EvalTaskStatus.RUNNING,
            expected_status=EvalTaskStatus.PENDING,
        )
        assert out["changed"] is False
        assert out["status"] == EvalTaskStatus.RUNNING

    def test_guard_does_not_clobber_paused(self, eval_task):
        # A pause landing between create and workflow start must survive: the
        # guarded update only touches a still-pending row.
        eval_task.status = EvalTaskStatus.PAUSED
        eval_task.save(update_fields=["status"])
        from tfc.temporal.eval_tasks.activities import _set_task_status_sync

        out = _set_task_status_sync(
            str(eval_task.id),
            EvalTaskStatus.RUNNING,
            expected_status=EvalTaskStatus.PENDING,
        )
        assert out["changed"] is False
        assert EvalTask.objects.get(id=eval_task.id).status == EvalTaskStatus.PAUSED

    def test_unconditional_set_to_terminal_stamps_end_time(self, eval_task):
        eval_task.status = EvalTaskStatus.RUNNING
        eval_task.save(update_fields=["status"])
        from tfc.temporal.eval_tasks.activities import _set_task_status_sync

        out = _set_task_status_sync(str(eval_task.id), EvalTaskStatus.FAILED)
        assert out["changed"] is True
        refreshed = EvalTask.objects.get(id=eval_task.id)
        assert refreshed.status == EvalTaskStatus.FAILED
        assert refreshed.end_time is not None


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestFinalizeActivitySync:
    def test_finalizes_when_drained(self, eval_task, make_pending_entries):
        make_pending_entries(eval_task, 2, status=EvalEntryStatus.COMPLETED)
        from tfc.temporal.eval_tasks.activities import _finalize_task_sync

        out = _finalize_task_sync(str(eval_task.id))
        assert out["finalized"] is True
        assert EvalTask.objects.get(id=eval_task.id).status == EvalTaskStatus.COMPLETED

    def test_not_finalized_while_pending(self, eval_task, make_pending_entries):
        make_pending_entries(eval_task, 1)  # still pending
        from tfc.temporal.eval_tasks.activities import _finalize_task_sync

        out = _finalize_task_sync(str(eval_task.id))
        assert out["finalized"] is False
        assert EvalTask.objects.get(id=eval_task.id).status != EvalTaskStatus.COMPLETED

    def test_missing_task_id_is_handled(self):
        from tfc.temporal.eval_tasks.activities import _get_task_state_sync

        with pytest.raises(EvalTask.DoesNotExist):
            _get_task_state_sync(str(uuid.uuid4()))


@pytest.mark.asyncio
async def test_the_reap_activity_carries_the_workflows_evidence_through(monkeypatch):
    """The flag has to survive the whole hop: workflow input -> ``ReapInput``
    -> activity wrapper -> ``_reap_sync``. Dropped anywhere in that chain it
    reads as "unknown", and the ninety-minute floor comes back silently."""
    import tfc.temporal.eval_tasks.activities as activities
    from tfc.temporal.eval_tasks.types import ReapInput

    seen = {}

    class NoopHeartbeater:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    def fake_sync_to_async(function, **_kwargs):
        async def invoke(*args, **kwargs):
            return function(*args, **kwargs)

        return invoke

    def capture(task_id, older_than_seconds, max_attempts, confirmed):
        seen.update(asked=older_than_seconds, confirmed=confirmed)
        return {"requeued": 0, "failed": 0, "older_than_seconds": older_than_seconds}

    monkeypatch.setattr(activities, "Heartbeater", NoopHeartbeater)
    monkeypatch.setattr(activities, "otel_sync_to_async", fake_sync_to_async)
    monkeypatch.setattr(activities, "_reap_sync", capture)

    await activities.reap_stale_running_activity(
        ReapInput(task_id="task-id", workflow_confirmed_stopped=True)
    )
    assert seen == {"asked": 600, "confirmed": True}

    await activities.reap_stale_running_activity(ReapInput(task_id="task-id"))
    assert seen == {"asked": 600, "confirmed": False}


def test_a_reap_with_nothing_in_flight_uses_the_requested_threshold():
    from tfc.temporal.eval_tasks.types import ReapInput
    from tracer.services.eval_tasks.reaper import (
        MIN_STALE_RUNNING_SECONDS,
        effective_stale_seconds,
    )

    asked = ReapInput.older_than_seconds
    assert effective_stale_seconds(asked, no_dispatch_in_flight=True) == asked
    assert effective_stale_seconds(asked) == MIN_STALE_RUNNING_SECONDS
    assert ReapInput(task_id="t").no_dispatch_in_flight is False


@pytest.mark.asyncio
async def test_the_reap_activity_passes_no_dispatch_in_flight_through(monkeypatch):
    import tfc.temporal.eval_tasks.activities as activities
    from tfc.temporal.eval_tasks.types import ReapInput

    seen = {}

    class NoopHeartbeater:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    def fake_sync_to_async(function, **_kwargs):
        async def invoke(*args, **kwargs):
            return function(*args, **kwargs)

        return invoke

    def capture(task_id, older_than_seconds, max_attempts, confirmed, **kwargs):
        seen.update(confirmed=confirmed, **kwargs)
        return {"requeued": 0, "failed": 0, "older_than_seconds": older_than_seconds}

    monkeypatch.setattr(activities, "Heartbeater", NoopHeartbeater)
    monkeypatch.setattr(activities, "otel_sync_to_async", fake_sync_to_async)
    monkeypatch.setattr(activities, "_reap_sync", capture)

    await activities.reap_stale_running_activity(
        ReapInput(task_id="task-id", no_dispatch_in_flight=True)
    )
    assert seen == {"confirmed": False, "no_dispatch_in_flight": True}

    seen.clear()
    since = "2026-01-01T00:00:00+00:00"
    await activities.reap_stale_running_activity(
        ReapInput(task_id="task-id", no_dispatch_in_flight=True, own_claims_since=since)
    )
    assert seen == {
        "confirmed": False,
        "no_dispatch_in_flight": True,
        "own_claims_since": since,
    }
    assert ReapInput(task_id="t").own_claims_since is None


def test_the_periodic_reap_is_due_once_its_interval_has_passed():
    from datetime import UTC, datetime

    from tfc.temporal.eval_tasks import workflows

    start = datetime(2026, 1, 1, tzinfo=UTC)
    interval = workflows._PERIODIC_REAP_INTERVAL
    assert interval == timedelta(seconds=600)
    assert not workflows._periodic_reap_due(start + interval / 2, start)
    assert workflows._periodic_reap_due(start + interval, start)


class TestReapStep:
    """The reap decision the continuous database-backoff loop makes before
    each claim. The loop itself is only driven end to end in e2e tests."""

    @staticmethod
    def _step(reaped, now, last_reap, patched=True):
        from tfc.temporal.eval_tasks import workflows

        asked = []

        def periodic_patched():
            asked.append(True)
            return patched

        result = workflows._reap_step(
            reaped=reaped,
            now=now,
            last_reap=last_reap,
            periodic_patched=periodic_patched,
        )
        return result, bool(asked)

    def test_the_start_reap_is_a_floor_reap(self):
        from datetime import UTC, datetime

        start = datetime(2026, 1, 1, tzinfo=UTC)
        (do_reap, periodic, last_reap), asked = self._step(False, start, start)
        assert (do_reap, periodic, last_reap) == (True, False, start)
        # Not due, so the patch is not consulted and no marker is recorded.
        assert not asked

    def test_idle_floor_reaps_do_not_restart_the_interval(self):
        from datetime import UTC, datetime

        from tfc.temporal.eval_tasks import workflows

        start = datetime(2026, 1, 1, tzinfo=UTC)
        interval = workflows._PERIODIC_REAP_INTERVAL
        last_reap = start
        # An idle poll that finds undrained work reaps at the floor every poll.
        for step in range(1, 5):
            now = start + step * interval / 5
            (do_reap, periodic, last_reap), _asked = self._step(False, now, last_reap)
            assert (do_reap, periodic, last_reap) == (True, False, start)
        (do_reap, periodic, last_reap), _asked = self._step(
            False, start + interval, last_reap
        )
        assert (do_reap, periodic) == (True, True)
        assert last_reap == start + interval

    def test_a_due_interval_reaps_periodically_and_restarts(self):
        from datetime import UTC, datetime

        from tfc.temporal.eval_tasks import workflows

        start = datetime(2026, 1, 1, tzinfo=UTC)
        interval = workflows._PERIODIC_REAP_INTERVAL
        (do_reap, periodic, last_reap), asked = self._step(True, start, start)
        assert (do_reap, periodic, last_reap) == (False, False, start)
        now = start + interval
        (do_reap, periodic, last_reap), asked = self._step(True, now, start)
        assert (do_reap, periodic, last_reap) == (True, True, now)
        assert asked

    def test_without_the_patch_there_is_no_periodic_reap(self):
        from datetime import UTC, datetime

        from tfc.temporal.eval_tasks import workflows

        start = datetime(2026, 1, 1, tzinfo=UTC)
        now = start + 3 * workflows._PERIODIC_REAP_INTERVAL
        (do_reap, periodic, last_reap), asked = self._step(
            True, now, start, patched=False
        )
        assert (do_reap, periodic, last_reap) == (False, False, start)
        assert asked
        (do_reap, periodic, last_reap), _asked = self._step(
            False, now, start, patched=False
        )
        assert (do_reap, periodic, last_reap) == (True, False, start)
