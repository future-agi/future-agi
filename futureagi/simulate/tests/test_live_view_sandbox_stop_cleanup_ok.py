"""End-to-end backend integration test for fake-guest script `sandbox_stop_cleanup_ok`."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.test import override_settings

from simulate.constants.live_view import (
    LiveAgentConnector,
    LiveRunStatus,
    LiveStageType,
    LiveTrialState,
    LiveTrialVerdict,
)
from simulate.models import HostedHarnessJob, RunStopRecord
from simulate.testing.fake_guest.schema import AwaitCancelStep
from simulate.tests.live_view_integration_helpers import (
    VirtualClock,
    assert_cost_contract,
    assert_resume_plan_refused,
    assert_resume_plan_resumable,
    assert_share_lifecycle,
    assert_stop_record_matches,
    run_fake_guest_integration,
)

COVERED_SCRIPT = "sandbox_stop_cleanup_ok"

pytestmark = pytest.mark.django_db(transaction=True)


def test_sandbox_stop_cleanup_ok_retry_interrupted_and_stop_history_t10_t21(
    organization, user, workspace, auth_client, storage
):
    clock = VirtualClock()
    stop_requested_seen = False

    def _on_first_step(_step_index: int, step, snapshot: dict, _replayer) -> None:
        nonlocal stop_requested_seen
        if isinstance(step, AwaitCancelStep):
            assert snapshot["run"]["status"] == LiveRunStatus.STOP_REQUESTED.value
            stop_requested_seen = True

    first_run = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        cancel_at_await=True,
        external_action_tools=("charge_customer_card",),
        clock=clock,
        on_step_complete=_on_first_step,
    )

    assert stop_requested_seen is True
    assert first_run.report.rejected_events == ()
    assert first_run.job.state == HostedHarnessJob.State.CANCELED

    first_final_run = first_run.final_snapshot["run"]
    assert first_final_run["status"] == LiveRunStatus.STOPPED.value
    assert first_final_run["agent"] == {
        "type_stage": LiveStageType.CHAT.value,
        "connector": LiveAgentConnector.GITHUB.value,
        "provider": None,
        "multi_agent": False,
    }
    assert first_final_run["counts"] == {
        "total": 4,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 1,
        "passed": 1,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 1,
        "not_started": 2,
    }
    assert_stop_record_matches(
        first_run.job,
        first_run.final_snapshot,
        expected_kind=RunStopRecord.Kind.SANDBOX.value,
        expected_status=RunStopRecord.Status.CONFIRMED.value,
        expected_confirmed_by=HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT.value,
        expected_provider=None,
        expected_history_len=1,
    )

    # T21: resume-plan lists the 3 unfinished trials, finished_count=1, and external tools.
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        assert_resume_plan_resumable(
            auth_client,
            first_run.execution.id,
            expected_finished_count=1,
            expected_unfinished_keys=first_run.execution_keys[1:],
            expected_external_tools=["charge_customer_card"],
        )

    # Trigger real in-place Retry interrupted (POST .../rerun-calls/ unfinished_only=True).
    clock.advance(60.0)
    with (
        override_settings(SIMULATE_LIVE_VIEW_ENABLED=True),
        clock.patch_timezone_now(),
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
    ):
        rerun_resp = auth_client.post(
            f"/simulate/test-executions/{first_run.execution.id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "unfinished_only": True},
            format="json",
        )
    assert rerun_resp.status_code in {200, 202}, rerun_resp.content
    first_run.job.refresh_from_db()

    # Replay resumed attempt 2 in place: trial 0 stays untouched; trials 1..3 complete.
    resumed_run = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        job=first_run.job,
        cancel_at_await=False,
        clock=clock,
    )

    assert resumed_run.report.attempt_number == 2
    assert resumed_run.report.receipts_sent == 3
    resumed_final = resumed_run.final_snapshot["run"]
    assert resumed_final["status"] == LiveRunStatus.COMPLETED.value
    assert resumed_final["counts"] == {
        "total": 4,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 4,
        "passed": 4,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 0,
        "not_started": 0,
    }
    assert all(
        trial["state"] == LiveTrialState.DONE.value
        and trial["verdict"] == LiveTrialVerdict.PASSED.value
        for trial in resumed_run.final_snapshot["trials"]
    )
    # T10: stop history survives resume even after attempt 2 completes.
    assert resumed_final["stop"] is None
    assert len(resumed_final["stops"]) == 1
    assert resumed_final["stops"][0]["kind"] == RunStopRecord.Kind.SANDBOX.value
    assert resumed_final["stops"][0]["status"] == RunStopRecord.Status.CONFIRMED.value
    assert RunStopRecord.no_workspace_objects.filter(job=first_run.job).count() == 1

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        assert_cost_contract(auth_client, first_run.execution.id)
        assert_resume_plan_refused(auth_client, first_run.execution.id)
        assert_share_lifecycle(
            auth_client,
            first_run.execution.id,
            expected_status=LiveRunStatus.COMPLETED.value,
            expected_counts=resumed_final["counts"],
        )


def test_sandbox_stop_history_survives_resume_and_second_stop_newest_first_t10(
    organization, user, workspace, auth_client, storage
):
    clock = VirtualClock()
    first_stop = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        cancel_at_await=True,
        clock=clock,
    )
    assert first_stop.final_snapshot["run"]["status"] == LiveRunStatus.STOPPED.value
    first_requested_at = first_stop.final_snapshot["run"]["stops"][0]["requested_at"]

    clock.advance(90.0)
    with (
        override_settings(SIMULATE_LIVE_VIEW_ENABLED=True),
        clock.patch_timezone_now(),
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
    ):
        rerun_resp = auth_client.post(
            f"/simulate/test-executions/{first_stop.execution.id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "unfinished_only": True},
            format="json",
        )
    assert rerun_resp.status_code in {200, 202}, rerun_resp.content
    first_stop.job.refresh_from_db()

    # Stop attempt 2 mid-flight as well (via TrialStep external cancel hook).
    from simulate.services.hosted_harness import request_cancellation

    stopped_second = False

    def _trigger_second_stop(_step_index: int, step, _snapshot: dict, replayer) -> None:
        nonlocal stopped_second
        if not stopped_second and getattr(step, "trial_ref", None) == 1:
            clock.advance(5.0)
            request_cancellation(replayer._job, "user_canceled")
            if replayer._cancel_event is not None:
                replayer._cancel_event.set()
            stopped_second = True

    second_stop = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        job=first_stop.job,
        cancel_at_await=False,
        clock=clock,
        on_step_complete=_trigger_second_stop,
    )

    assert stopped_second is True
    assert second_stop.final_snapshot["run"]["status"] == LiveRunStatus.STOPPED.value
    stops = assert_stop_record_matches(
        first_stop.job,
        second_stop.final_snapshot,
        expected_kind=RunStopRecord.Kind.SANDBOX.value,
        expected_status=RunStopRecord.Status.CONFIRMED.value,
        expected_confirmed_by=HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT.value,
        expected_provider=None,
        expected_history_len=2,
    )
    assert stops[0]["requested_at"] > stops[1]["requested_at"]
    assert stops[1]["requested_at"] == first_requested_at
