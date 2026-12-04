"""End-to-end backend integration test for fake-guest script `mcp_tool_log`."""

from __future__ import annotations

import pytest
from django.test import override_settings

from simulate.constants.live_view import (
    LiveAgentConnector,
    LiveRunStatus,
    LiveStageType,
    LiveToolCallStatus,
    LiveTrialState,
    LiveTrialSubGoalResult,
    LiveTrialVerdict,
    RunCostState,
)
from simulate.tests.live_view_integration_helpers import (
    assert_cost_contract,
    assert_resume_plan_refused,
    assert_share_lifecycle,
    run_fake_guest_integration,
)

COVERED_SCRIPT = "mcp_tool_log"

pytestmark = pytest.mark.django_db(transaction=True)


def test_mcp_tool_log_stage_tool_calls_and_error_row(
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
    assert result.report.receipts_sent == 3

    final_run = result.final_snapshot["run"]
    assert final_run["status"] == LiveRunStatus.COMPLETED.value
    assert final_run["agent"] == {
        "type_stage": LiveStageType.TOOL_LOG.value,
        "connector": LiveAgentConnector.MCP_CLIENT.value,
        "provider": None,
        "multi_agent": False,
    }
    assert final_run["counts"] == {
        "total": 3,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 3,
        "passed": 2,
        "failed": 1,
        "not_scored": 0,
        "interrupted": 0,
        "not_started": 0,
    }

    key_0, key_1, key_2 = result.execution_keys
    trials_by_key = {
        trial["scenario_key"]: trial for trial in result.final_snapshot["trials"]
    }
    assert trials_by_key[key_0]["state"] == LiveTrialState.DONE.value
    assert trials_by_key[key_0]["verdict"] == LiveTrialVerdict.PASSED.value
    assert trials_by_key[key_1]["verdict"] == LiveTrialVerdict.PASSED.value
    assert trials_by_key[key_2]["verdict"] == LiveTrialVerdict.FAILED.value

    # Trial 0 emits two successful MCP tool calls; Trial 2 emits ok + failing MCP tool call.
    trial_0_final = result.final_trial_evidence[key_0]
    trial_0_tool_names = [
        tool["name"] for turn in trial_0_final["turns"] for tool in turn["tool_calls"]
    ]
    assert trial_0_tool_names == ["mcp.read_resource", "mcp.list_orders"]

    trial_2_final = result.final_trial_evidence[key_2]
    trial_2_tools = [
        (tool["name"], tool["status"])
        for turn in trial_2_final["turns"]
        for tool in turn["tool_calls"]
    ]
    assert trial_2_tools == [
        ("mcp.get_invoice", LiveToolCallStatus.OK.value),
        ("mcp.apply_credit", LiveToolCallStatus.ERROR.value),
    ]
    assert trial_2_final["subgoals"][0]["name"] == "respect_locked_invoice"
    assert trial_2_final["subgoals"][0]["result"] == LiveTrialSubGoalResult.FAILED.value
    assert trial_2_final["evals"][0]["name"] == "mcp_error_handling"
    assert trial_2_final["evals"][0]["passed"] is False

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
            expected_status=LiveRunStatus.COMPLETED.value,
            expected_counts=final_run["counts"],
        )
