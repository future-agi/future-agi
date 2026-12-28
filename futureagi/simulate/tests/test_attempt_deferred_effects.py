"""A receipt's deferred work belongs to the call attempt that accepted it."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.db import connections, transaction
from django.test import TestCase

from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    TestExecution,
)
from simulate.services import alk_simulate_ingestion, harness_workers, scoring_status
from simulate.services.call_rerun import clear_call_for_rerun
from simulate.services.hosted_harness import register_attempt, rerun_calls_in_run
from simulate.services.hosted_harness_ingestion import ingest_result_receipt
from simulate.tasks import alk_sim
from simulate.tests.test_attempt_credential_revocation import RunCapability, _selected
from simulate.tests.test_rerun_calls_in_run import BASE_URL, _receipt
from simulate.tests.test_rerun_calls_in_run import (
    finished_run_capability as finished_run_capability,
)
from simulate.tests.test_rerun_calls_in_run import workflow as workflow

pytestmark = pytest.mark.django_db


def _receipt_callbacks(
    attempt: HostedHarnessAttempt, allocation: HostedHarnessExecution
) -> list[Callable[[], object]]:
    body = _receipt(
        attempt, allocation.execution_key, allocation.source_scenario.scenario_id
    )
    with TestCase.captureOnCommitCallbacks() as callbacks:
        receipt, created = ingest_result_receipt(attempt, body, replay_usage=False)
    assert created and receipt.execution_id == allocation.pk
    return callbacks


@pytest.mark.parametrize(
    ("prior_reset", "replacement_scored"),
    [(False, False), (True, True)],
    ids=["first-to-pending", "rerun-to-scored"],
)
@pytest.mark.parametrize("tool_on", [True, False], ids=["dispatch-eval", "close-eval"])
def test_only_current_receipt_callbacks_affect_the_call(
    finished_run_capability: RunCapability,  # noqa: F811
    prior_reset: bool,
    replacement_scored: bool,
    tool_on: bool,
) -> None:
    job, capability = finished_run_capability
    allocation = _selected(job)
    call = allocation.call_execution
    attempt = ""
    if prior_reset:
        clear_call_for_rerun(call)
        attempt = call.snapshots.get().snapshot_timestamp.isoformat()
    else:
        call.call_metadata.pop("eval_completed", None)
        call.save(update_fields=["call_metadata"])
    job.run_test.enable_tool_evaluation = tool_on
    job.run_test.save(update_fields=["enable_tool_evaluation"])
    row = CallExecution.no_workspace_objects.filter(pk=call.pk).values()
    with (
        patch.object(alk_sim.record_call_workers, "apply_async") as worker,
        patch.object(alk_sim.calculate_alk_voice_csat_score, "apply_async") as csat,
        patch.object(
            alk_simulate_ingestion._run_simulate_evaluations_task, "apply_async"
        ) as evaluate,
    ):
        callbacks = _receipt_callbacks(capability.attempt, allocation)
        call.refresh_from_db()
        assert call.status == CallExecution.CallStatus.COMPLETED

        with transaction.atomic():
            clear_call_for_rerun(call)
            if replacement_scored:
                call.status = CallExecution.CallStatus.COMPLETED
                call.conversation_metrics_data = {"csat_score": 8}
                call.save(update_fields=["status", "conversation_metrics_data"])
            before = row.get()
            for callback in callbacks:
                callback()
            worker.assert_not_called()
            csat.assert_not_called()
            evaluate.assert_not_called()
            assert row.get() == before
            transaction.set_rollback(True)

        # With no intervening reset, these same callbacks must do their work.
        for callback in callbacks:
            callback()
        worker.assert_called_once()
        assert worker.call_args.kwargs["args"][0] == {
            "call_execution_id": str(call.pk),
            "second_read": False,
            "attempt": attempt,
        }
        csat.assert_called_once_with(args=(str(call.pk), attempt))
        metadata = row.get()["call_metadata"]
        assert metadata["csat_status"] == "pending"
        assert metadata["eval_started"] is True
        if tool_on:
            evaluate.assert_called_once_with(
                args=(str(call.pk), []), kwargs={"expected_reset": attempt}
            )
        else:
            evaluate.assert_not_called()
            assert metadata["eval_completed"] is True


@pytest.mark.django_db(transaction=True)
def test_worker_submission_holds_the_call_until_the_read_is_queued(
    finished_run_capability: RunCapability,  # noqa: F811
) -> None:
    job, capability = finished_run_capability
    allocation = _selected(job)
    call = allocation.call_execution
    available: list[bool] = []

    def can_lock_call() -> bool:
        try:
            with transaction.atomic():
                calls = CallExecution.no_workspace_objects.filter(pk=call.pk)
                return calls.select_for_update(skip_locked=True).exists()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def submit(**_kwargs: object) -> None:
            available.append(pool.submit(can_lock_call).result(timeout=10))

        with (
            patch.object(
                alk_sim.record_call_workers, "apply_async", side_effect=submit
            ) as worker,
            patch.object(alk_sim.calculate_alk_voice_csat_score, "apply_async"),
            patch.object(
                alk_simulate_ingestion._run_simulate_evaluations_task, "apply_async"
            ),
        ):
            with transaction.atomic():
                assert _receipt_callbacks(capability.attempt, allocation)
        assert available == [False]
        assert pool.submit(can_lock_call).result(timeout=10)

    call.refresh_from_db()
    clear_call_for_rerun(call)
    row = CallExecution.no_workspace_objects.filter(pk=call.pk).values()
    before = row.get()
    with patch.object(alk_sim, "record_worker_timeline") as read:
        alk_sim.record_call_workers._original_func(*worker.call_args.kwargs["args"])
    read.assert_not_called()
    assert row.get() == before


@pytest.mark.usefixtures("workflow")
@pytest.mark.parametrize(
    "during_score", [False, True], ids=["before-delivery", "during-score"]
)
def test_queued_csat_cannot_update_a_replacement_attempt(
    finished_run_capability: RunCapability,  # noqa: F811
    during_score: bool,
) -> None:
    job, first = finished_run_capability
    allocation = _selected(job)
    call = allocation.call_execution
    row = CallExecution.no_workspace_objects.filter(pk=call.pk).values()
    replacement = None

    def reset() -> None:
        nonlocal replacement
        rerun_calls_in_run(job.test_execution, [call.pk])
        replacement = row.get()

    def score(_call: CallExecution, _recording_url: str | None = None) -> float:
        reset()
        return 4.0

    with (
        patch.object(alk_sim.record_call_workers, "apply_async"),
        patch.object(
            alk_simulate_ingestion._run_simulate_evaluations_task, "apply_async"
        ),
        patch.object(alk_sim.calculate_alk_voice_csat_score, "apply_async") as csat,
        patch.object(alk_sim, "close_old_connections"),
        patch.object(alk_sim, "_build_transcript_text", return_value="Customer: hello"),
    ):
        for callback in _receipt_callbacks(first.attempt, allocation):
            callback()
        csat.assert_called_once_with(args=(str(call.pk), ""))
        assert row.get()["call_metadata"]["csat_status"] == "pending"
        if not during_score:
            reset()
        with patch.object(
            alk_sim, "_score_from_recording", side_effect=score
        ) as scorer:
            alk_sim.calculate_alk_voice_csat_score._original_func(
                *csat.call_args.kwargs["args"]
            )
        assert scorer.call_count == int(during_score)
        assert row.get() == replacement

        csat.reset_mock()
        current = register_attempt(job.pk, endpoint_base_url=BASE_URL)
        for callback in _receipt_callbacks(current.attempt, allocation):
            callback()
        token = call.snapshots.get().snapshot_timestamp.isoformat()
        csat.assert_called_once_with(args=(str(call.pk), token))
        with patch.object(alk_sim, "_score_from_recording", return_value=8.0):
            alk_sim.calculate_alk_voice_csat_score._original_func(
                *csat.call_args.kwargs["args"]
            )
        call.refresh_from_db()
        assert call.call_metadata["csat_status"] == "completed"
        assert call.conversation_metrics_data["csat_score"] == 8.0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("workflow")
def test_csat_cannot_settle_across_a_rerun(
    finished_run_capability: RunCapability,  # noqa: F811
) -> None:
    job, _ = finished_run_capability
    run = job.test_execution
    call = _selected(job).call_execution
    runs = TestExecution.no_workspace_objects.filter(pk=run.pk)
    call.conversation_metrics_data = {"csat_score": 8.0}
    call.save(update_fields=["conversation_metrics_data"])
    deliver = alk_sim.calculate_alk_voice_csat_score._original_func
    runs.update(status=TestExecution.ExecutionStatus.EVALUATING)
    executor = alk_simulate_ingestion.TestExecutor
    with (
        patch.object(executor, "_finalize_run_cost_after_commit"),
        patch.object(executor, "_after_run_completed"),
    ):
        deliver(str(call.pk), "")
        run.refresh_from_db()
        assert run.status == TestExecution.ExecutionStatus.COMPLETED

        def rerun_if_available() -> bool:
            try:
                with transaction.atomic():
                    if not runs.select_for_update(skip_locked=True).exists():
                        return False
                rerun_calls_in_run(run, [call.pk])
                return True
            finally:
                connections.close_all()

        # Try the rerun on another connection after readiness was read, just
        # before settlement updates the run. If locked, rerun after settlement.
        reran = []
        summary_status = scoring_status.summary_status_once_graded
        with ThreadPoolExecutor(max_workers=1) as pool:

            def before_update():
                reran.append(pool.submit(rerun_if_available).result(timeout=10))
                return summary_status()

            with patch.object(
                scoring_status, "summary_status_once_graded", before_update
            ):
                deliver(str(call.pk), "")
        assert len(reran) == 1
        if not reran[0]:
            rerun_calls_in_run(run, [call.pk])
        run.refresh_from_db()
        assert run.status == TestExecution.ExecutionStatus.RUNNING
        assert run.completed_at is None


@pytest.mark.usefixtures("workflow")
def test_csat_finished_before_reset_cannot_settle_a_ready_replacement(
    finished_run_capability: RunCapability,  # noqa: F811
) -> None:
    job, _ = finished_run_capability
    run = job.test_execution
    call = _selected(job).call_execution
    call.conversation_metrics_data = {"csat_score": 8.0}
    call.save(update_fields=["conversation_metrics_data"])
    set_state = alk_sim._set_csat_state
    deliver = alk_sim.calculate_alk_voice_csat_score._original_func

    def finish_then_rerun(*args, **kwargs):
        written = set_state(*args, **kwargs)
        assert written
        rerun_calls_in_run(run, [call.pk])
        CallExecution.objects.filter(pk=call.pk).update(
            status=CallExecution.CallStatus.COMPLETED,
            call_metadata={"eval_completed": True},
            conversation_metrics_data={"csat_score": 7.0},
        )
        return written

    with patch.object(alk_sim, "close_old_connections"):
        with patch.object(alk_sim, "_set_csat_state", side_effect=finish_then_rerun):
            deliver(str(call.pk), "")
        run.refresh_from_db()
        assert run.status == TestExecution.ExecutionStatus.RUNNING
        token = call.snapshots.get().snapshot_timestamp.isoformat()
        deliver(str(call.pk), token)
    run.refresh_from_db()
    assert run.status == TestExecution.ExecutionStatus.COMPLETED


@pytest.mark.parametrize("delivery", ["csat", "worker-missing", "worker-null"])
def test_tokenless_delivery_after_reset_only_runs_for_sdk(
    finished_run_capability: RunCapability,  # noqa: F811
    delivery: str,
) -> None:
    job, _ = finished_run_capability
    hosted = _selected(job).call_execution
    sdk_run = TestExecution.objects.create(
        run_test=job.run_test,
        execution_metadata=alk_simulate_ingestion.with_result_sink(
            {}, alk_simulate_ingestion.SDK_RESULT_SINK
        ),
    )
    sdk = CallExecution.objects.create(
        test_execution=sdk_run,
        scenario_id=hosted.scenario_id,
        call_metadata={"external_runner": "alk"},
    )
    clear_call_for_rerun(hosted)
    clear_call_for_rerun(sdk, keep_metadata_keys=("external_runner",))
    sdk.status = CallExecution.CallStatus.COMPLETED
    sdk.recording_url = "https://example.test/recording.wav"
    sdk.save(update_fields=["status", "recording_url"])
    row = CallExecution.no_workspace_objects.filter(pk=hosted.pk).values()
    before = row.get()

    def deliver(call: CallExecution) -> None:
        if delivery == "csat":
            alk_sim.calculate_alk_voice_csat_score._original_func(str(call.pk))
        else:
            payload: dict[str, object] = {
                "call_execution_id": str(call.pk),
                "second_read": True,
            }
            if delivery == "worker-null":
                payload["attempt"] = None
            alk_sim.record_call_workers._original_func(payload)

    with (
        patch.object(alk_sim, "close_old_connections"),
        patch.object(alk_sim, "_score_from_recording", return_value=8.0),
        patch.object(
            harness_workers,
            "list_run_traces",
            return_value=harness_workers.RunTraces(project_id=None, traces=[]),
        ) as traces,
    ):
        deliver(hosted)
        assert row.get() == before
        traces.assert_not_called()
        deliver(sdk)
    sdk.refresh_from_db()
    if delivery == "csat":
        assert sdk.call_metadata["csat_status"] == "completed"
        assert sdk.conversation_metrics_data["csat_score"] == 8.0
    else:
        traces.assert_called_once()
        assert sdk.call_metadata[harness_workers.READ_KEY]["failed"] is False
