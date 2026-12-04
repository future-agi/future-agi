"""End-to-end backend integration test for fake-guest script `infra_failures`."""

from __future__ import annotations

import pytest
from django.test import override_settings

from simulate.constants.live_ended_reasons import (
    ENVIRONMENT_NOT_READY_TEXT,
    FailureDomain,
    LiveEndedReasonCode,
)
from simulate.constants.live_view import (
    LiveRunStatus,
    LiveTrialState,
    LiveTrialVerdict,
    LiveViewEventType,
    RunCostState,
)
from simulate.tests.live_view_integration_helpers import (
    assert_cost_contract,
    assert_resume_plan_resumable,
    assert_share_lifecycle,
    run_fake_guest_integration,
)

COVERED_SCRIPT = "infra_failures"

pytestmark = pytest.mark.django_db(transaction=True)


def test_infra_failures_classified_outside_agent_and_resumable_t16(
    organization, user, workspace, auth_client, storage
):
    result = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
    )

    assert result.report.rejected_events == ()
    assert result.report.receipts_sent == 4

    # Never counted infrastructure failures as agent failures at any step (T16).
    assert all(
        obs.snapshot["run"]["counts"]["failed"] == 0 for obs in result.observations
    )

    rest_types = {item["type"] for item in result.rest_events}
    assert LiveViewEventType.WORLD_UNHEALTHY.value in rest_types
    assert LiveViewEventType.SCENARIO_RETRIED.value in rest_types

    final_run = result.final_snapshot["run"]
    assert final_run["status"] == LiveRunStatus.INTERRUPTED.value
    assert final_run["counts"] == {
        "total": 4,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 1,
        "passed": 1,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 2,
        "not_started": 1,
    }
    assert final_run["resume"]["resumable"] is True
    assert final_run["resume"]["finished"] == 1
    assert final_run["resume"]["unfinished"] == 3

    key_0, key_1, key_2, key_3 = result.execution_keys
    trials_by_key = {
        trial["scenario_key"]: trial for trial in result.final_snapshot["trials"]
    }
    assert trials_by_key[key_0]["state"] == LiveTrialState.DONE.value
    assert trials_by_key[key_0]["verdict"] == LiveTrialVerdict.PASSED.value

    for scenario_key, expected_code in (
        (key_1, LiveEndedReasonCode.AGENT_NOT_READY_IN_TIME.value),
        (key_2, LiveEndedReasonCode.WORLD_UNAVAILABLE.value),
    ):
        trial = trials_by_key[scenario_key]
        assert trial["state"] == LiveTrialState.INTERRUPTED.value
        assert trial["verdict"] is None
        assert trial["ended_reason"]["code"] == expected_code
        assert trial["ended_reason"]["domain"] == FailureDomain.INFRASTRUCTURE.value
        assert trial["ended_reason"]["text"] == ENVIRONMENT_NOT_READY_TEXT

        final_evidence = result.final_trial_evidence[scenario_key]
        assert final_evidence["final"] is True
        assert final_evidence["turns"] == []
        assert final_evidence["recording"] is None

    assert trials_by_key[key_3]["state"] == LiveTrialState.NOT_STARTED.value
    assert trials_by_key[key_3]["verdict"] is None

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        assert_cost_contract(
            auth_client,
            result.execution.id,
            expected_state=RunCostState.PROVISIONAL.value,
            expected_credits_total=0.0,
        )
        assert_resume_plan_resumable(
            auth_client,
            result.execution.id,
            expected_finished_count=1,
            expected_unfinished_keys=[key_1, key_2, key_3],
        )
        assert_share_lifecycle(
            auth_client,
            result.execution.id,
            expected_status=LiveRunStatus.INTERRUPTED.value,
            expected_counts={
                "total": 4,
                "queued": 0,
                "running": 0,
                "grading": 0,
                "done": 1,
                "passed": 1,
                "failed": 0,
                "not_scored": 0,
                "interrupted": 0,
                "not_started": 3,
            },
        )
