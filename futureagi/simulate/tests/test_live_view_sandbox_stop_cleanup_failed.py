"""End-to-end backend integration test for fake-guest script `sandbox_stop_cleanup_failed`."""

from __future__ import annotations

import pytest
from django.test import override_settings

from simulate.constants.live_view import (
    LiveAgentConnector,
    LiveRunStatus,
    LiveStageType,
    LiveTrialState,
    LiveTrialVerdict,
    RunCostState,
)
from simulate.models import HostedHarnessJob, RunStopRecord
from simulate.testing.fake_guest.schema import AwaitCancelStep
from simulate.tests.live_view_integration_helpers import (
    assert_cost_contract,
    assert_resume_plan_refused,
    assert_share_lifecycle,
    assert_stop_record_matches,
    run_fake_guest_integration,
)

COVERED_SCRIPT = "sandbox_stop_cleanup_failed"

pytestmark = pytest.mark.django_db(transaction=True)


def test_sandbox_stop_cleanup_failed_never_shows_stopped(
    organization, user, workspace, auth_client, storage
):
    stop_requested_seen = False

    def _on_step_complete(_step_index: int, step, snapshot: dict, _replayer) -> None:
        nonlocal stop_requested_seen
        if isinstance(step, AwaitCancelStep):
            assert snapshot["run"]["status"] == LiveRunStatus.STOP_REQUESTED.value
            assert (
                snapshot["run"]["stop"]["status"]
                == RunStopRecord.Status.REQUESTED.value
            )
            stop_requested_seen = True

    result = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        cancel_at_await=True,
        on_step_complete=_on_step_complete,
    )

    assert stop_requested_seen is True
    assert result.report.rejected_events == ()
    assert result.job.state == HostedHarnessJob.State.CLEANING_UP

    # Must never transition to STOPPED at any step.
    assert all(
        obs.snapshot["run"]["status"] != LiveRunStatus.STOPPED.value
        for obs in result.observations
    )

    final_run = result.final_snapshot["run"]
    assert final_run["status"] == LiveRunStatus.CLEANUP_FAILED.value
    assert final_run["agent"] == {
        "type_stage": LiveStageType.CHAT.value,
        "connector": LiveAgentConnector.GITHUB.value,
        "provider": None,
        "multi_agent": False,
    }
    assert final_run["counts"] == {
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
        result.job,
        result.final_snapshot,
        expected_kind=RunStopRecord.Kind.SANDBOX.value,
        expected_status=RunStopRecord.Status.CLEANUP_FAILED.value,
        expected_confirmed_by=HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED.value,
        expected_provider=None,
        expected_history_len=1,
    )

    key_0, key_1, key_2, key_3 = result.execution_keys
    trials_by_key = {
        trial["scenario_key"]: trial for trial in result.final_snapshot["trials"]
    }
    assert trials_by_key[key_0]["state"] == LiveTrialState.DONE.value
    assert trials_by_key[key_0]["verdict"] == LiveTrialVerdict.PASSED.value
    assert trials_by_key[key_1]["state"] == LiveTrialState.INTERRUPTED.value
    assert trials_by_key[key_1]["verdict"] is None
    assert trials_by_key[key_2]["state"] == LiveTrialState.NOT_STARTED.value
    assert trials_by_key[key_3]["state"] == LiveTrialState.NOT_STARTED.value

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        assert_cost_contract(
            auth_client,
            result.execution.id,
            expected_state=RunCostState.PROVISIONAL.value,
            expected_credits_total=0.0,
        )
        assert_resume_plan_refused(auth_client, result.execution.id)
        assert_share_lifecycle(
            auth_client,
            result.execution.id,
            expected_status=LiveRunStatus.CLEANUP_FAILED.value,
            expected_counts=final_run["counts"],
        )
