"""End-to-end backend integration test for fake-guest script `sandbox_stop_cleanup_ok`."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import override_settings

from simulate.constants.live_ended_reasons import FailureDomain
from simulate.constants.live_view import (
    LiveAgentConnector,
    LiveRunStatus,
    LiveStageType,
    LiveTrialState,
    LiveTrialVerdict,
    RunCostState,
)
from simulate.models import HostedHarnessJob, HostedHarnessReceipt, RunStopRecord
from simulate.testing.fake_guest.schema import AwaitCancelStep
from simulate.tests.live_view_integration_helpers import (
    VirtualClock,
    assert_cost_contract,
    assert_resume_plan_refused,
    assert_resume_plan_resumable,
    assert_share_lifecycle,
    assert_stop_record_matches,
    build_usage_record,
    report_attempt_usage,
    run_fake_guest_integration,
    seal_attempt_cleanup_usage,
    seed_sim_plan_pricing,
)

COVERED_SCRIPT = "sandbox_stop_cleanup_ok"

pytestmark = pytest.mark.django_db(transaction=True)


def test_sandbox_stop_cleanup_ok_retry_interrupted_and_stop_history_t10_t21(
    organization, user, workspace, auth_client, storage
):
    seed_sim_plan_pricing(organization=organization, text_usd_per_token="0.00001")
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

    key_0, key_1, key_2, key_3 = first_run.execution_keys

    # T22: record Attempt 1 usage (trial 0 billable = 2000 tokens -> 2.0 credits;
    # trial 1 platform_sync/user_canceled excluded -> 0.0 credits).
    attempt_1_trial_0_record = build_usage_record(
        action="text_call",
        execution_key=key_0,
        amount=2000,
        occurred_at=clock.now,
    )
    attempt_1_trial_1_excluded_record = build_usage_record(
        action="text_call",
        execution_key=key_1,
        amount=1500,
        occurred_at=clock.now,
        outcome="failed",
        failure_domain=FailureDomain.PLATFORM_SYNC.value,
    )
    report_attempt_usage(
        first_run.attempt,
        [attempt_1_trial_0_record, attempt_1_trial_1_excluded_record],
    )

    trial_0_receipt_before_resume = HostedHarnessReceipt.no_workspace_objects.get(
        job=first_run.job,
        execution__execution_key=key_0,
    )

    # T21 & T22: check resume plan + unsealed provisional -> sealed final cost on Attempt 1.
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        assert_resume_plan_resumable(
            auth_client,
            first_run.execution.id,
            expected_finished_count=1,
            expected_unfinished_keys=first_run.execution_keys[1:],
            expected_external_tools=["charge_customer_card"],
        )

        unsealed_attempt_1_cost = assert_cost_contract(
            auth_client,
            first_run.execution.id,
            expected_state=RunCostState.PROVISIONAL.value,
            expected_credits_total=2.0,
            expected_final_reason_substring="usage seal",
            expect_not_in_total_substrings=(
                "excluded due to infrastructure failure",
                "not started",
            ),
        )
        assert unsealed_attempt_1_cost["by_action"] == [
            {
                "action": "text_call",
                "quantity": 2000.0,
                "unit": "tokens",
                "rate": 0.001,
                "credits": 2.0,
                "share": 1.0,
            }
        ]

        seal_attempt_cleanup_usage(
            first_run.attempt,
            sealed_at=clock.now + timedelta(seconds=30),
        )
        sealed_attempt_1_cost = assert_cost_contract(
            auth_client,
            first_run.execution.id,
            expected_state=RunCostState.FINAL.value,
            expected_credits_total=2.0,
            expected_final_reason_substring="sealed",
            expect_not_in_total_substrings=(
                "excluded due to infrastructure failure",
                "not started",
            ),
        )
        assert sealed_attempt_1_cost["by_action"] == [
            {
                "action": "text_call",
                "quantity": 2000.0,
                "unit": "tokens",
                "rate": 0.001,
                "credits": 2.0,
                "share": 1.0,
            }
        ]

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

    # T21: finished trial 0 was never re-executed and retains its Attempt 1 receipt untouched.
    trial_0_receipts = list(
        HostedHarnessReceipt.no_workspace_objects.filter(
            job=first_run.job,
            execution__execution_key=key_0,
        )
    )
    assert len(trial_0_receipts) == 1
    assert trial_0_receipts[0].id == trial_0_receipt_before_resume.id
    assert trial_0_receipts[0].attempt_id == first_run.attempt.id

    # T22: record Attempt 2 usage only for the 3 resumed trials (1000 + 1500 + 2500 = 5000 tokens -> 5.0 credits).
    # Total across resume must equal Attempt 1 finished trial 0 (2.0) + Attempt 2 resumed trials (5.0) = 7.0.
    attempt_2_records = [
        build_usage_record(
            action="text_call",
            execution_key=key_1,
            amount=1000,
            occurred_at=clock.now,
        ),
        build_usage_record(
            action="text_call",
            execution_key=key_2,
            amount=1500,
            occurred_at=clock.now,
        ),
        build_usage_record(
            action="text_call",
            execution_key=key_3,
            amount=2500,
            occurred_at=clock.now,
        ),
    ]
    report_attempt_usage(resumed_run.attempt, attempt_2_records)
    first_run.attempt.refresh_from_db()
    assert first_run.attempt.usage_report is not None
    assert first_run.attempt.usage_report["records"] == [
        attempt_1_trial_0_record,
        attempt_1_trial_1_excluded_record,
    ]
    assert resumed_run.attempt.usage_report is not None
    assert all(
        record["scenario_key"] != key_0
        for record in resumed_run.attempt.usage_report["records"]
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        # Attempt 2 is not yet sealed -> state is provisional with exact 7.0 total (no double-charge on trial 0).
        unsealed_resumed_cost = assert_cost_contract(
            auth_client,
            first_run.execution.id,
            expected_state=RunCostState.PROVISIONAL.value,
            expected_credits_total=7.0,
            expected_final_reason_substring="usage seal",
        )
        assert unsealed_resumed_cost["by_action"] == [
            {
                "action": "text_call",
                "quantity": 7000.0,
                "unit": "tokens",
                "rate": 0.001,
                "credits": 7.0,
                "share": 1.0,
            }
        ]

        # Seal Attempt 2 -> flips to final with exact 7.0 total and both seal events in history.
        seal_attempt_cleanup_usage(
            resumed_run.attempt,
            sealed_at=clock.now + timedelta(seconds=30),
        )
        final_resumed_cost = assert_cost_contract(
            auth_client,
            first_run.execution.id,
            expected_state=RunCostState.FINAL.value,
            expected_credits_total=7.0,
            expected_final_reason_substring="sealed",
        )
        assert final_resumed_cost["by_action"] == [
            {
                "action": "text_call",
                "quantity": 7000.0,
                "unit": "tokens",
                "rate": 0.001,
                "credits": 7.0,
                "share": 1.0,
            }
        ]
        history_events = [row["event"] for row in final_resumed_cost["history"]]
        assert "Attempt 1: Usage sealed" in history_events
        assert "Attempt 2: Usage sealed" in history_events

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
