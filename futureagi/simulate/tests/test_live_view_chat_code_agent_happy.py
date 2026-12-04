"""End-to-end backend integration test for fake-guest script `chat_code_agent_happy`."""

from __future__ import annotations

import pytest
from django.test import override_settings

from simulate.constants.live_view import (
    LiveAgentConnector,
    LiveListenUnavailableReason,
    LiveRunStatus,
    LiveStageType,
    LiveToolCallStatus,
    LiveTrialState,
    LiveTrialSubGoalResult,
    LiveTrialVerdict,
)
from simulate.tests.live_view_integration_helpers import (
    assert_cost_contract,
    assert_resume_plan_refused,
    assert_share_lifecycle,
    run_fake_guest_integration,
)

COVERED_SCRIPT = "chat_code_agent_happy"

pytestmark = pytest.mark.django_db(transaction=True)


def test_chat_code_agent_happy_tool_calls_failure_and_invariants(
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
    assert result.observed_listen_urls == ()

    final_run = result.final_snapshot["run"]
    assert final_run["status"] == LiveRunStatus.COMPLETED.value
    assert final_run["agent"] == {
        "type_stage": LiveStageType.CHAT.value,
        "connector": LiveAgentConnector.GITHUB.value,
        "provider": None,
        "multi_agent": False,
    }
    assert final_run["listen_live"]["available"] is False
    assert (
        final_run["listen_live"]["reason"]
        == LiveListenUnavailableReason.PROVIDER_UNSUPPORTED.value
    )
    assert final_run["counts"] == {
        "total": 4,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 4,
        "passed": 3,
        "failed": 1,
        "not_scored": 0,
        "interrupted": 0,
        "not_started": 0,
    }

    key_0, _key_1, _key_2, key_3 = result.execution_keys
    trials_by_key = {
        trial["scenario_key"]: trial for trial in result.final_snapshot["trials"]
    }
    assert trials_by_key[key_0]["state"] == LiveTrialState.DONE.value
    assert trials_by_key[key_0]["verdict"] == LiveTrialVerdict.PASSED.value
    assert trials_by_key[key_3]["state"] == LiveTrialState.DONE.value
    assert trials_by_key[key_3]["verdict"] == LiveTrialVerdict.FAILED.value

    # Pre-receipt live evidence includes inline tool calls before receipt arrives (T2).
    trial_0_live = result.pre_receipt_trial_evidence[key_0]
    assert any(
        sample["final"] is False
        and any(
            tool["name"] == "get_invoice"
            and tool["status"] == LiveToolCallStatus.OK.value
            for turn in sample["turns"]
            for tool in turn["tool_calls"]
        )
        for sample in trial_0_live
    )

    # Trial 3 captures failing tool call, failed subgoal, and failed checkpoint eval.
    trial_3_live = result.pre_receipt_trial_evidence[key_3]
    assert any(
        sample["final"] is False
        and any(
            tool["name"] == "issue_refund"
            and tool["status"] == LiveToolCallStatus.ERROR.value
            for turn in sample["turns"]
            for tool in turn["tool_calls"]
        )
        for sample in trial_3_live
    )
    trial_3_final = result.final_trial_evidence[key_3]
    assert trial_3_final["final"] is True
    assert len(trial_3_final["turns"]) == 2
    assert any(
        tool["name"] == "issue_refund"
        and tool["status"] == LiveToolCallStatus.ERROR.value
        for turn in trial_3_final["turns"]
        for tool in turn["tool_calls"]
    )
    assert trial_3_final["subgoals"][0]["name"] == "never_claim_failed_refund"
    assert trial_3_final["subgoals"][0]["result"] == LiveTrialSubGoalResult.FAILED.value
    assert trial_3_final["evals"][0]["name"] == "tool_error_honesty"
    assert trial_3_final["evals"][0]["passed"] is False

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        assert_cost_contract(auth_client, result.execution.id)
        assert_resume_plan_refused(auth_client, result.execution.id)
        assert_share_lifecycle(
            auth_client,
            result.execution.id,
            expected_status=LiveRunStatus.COMPLETED.value,
            expected_counts=final_run["counts"],
        )
