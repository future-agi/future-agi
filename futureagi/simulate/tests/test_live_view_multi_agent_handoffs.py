"""End-to-end backend integration test for fake-guest script `multi_agent_handoffs`."""

from __future__ import annotations

import pytest
from django.test import override_settings

from simulate.constants.live_view import (
    LiveAgentConnector,
    LiveRunStatus,
    LiveStageType,
    LiveTrialSubGoalResult,
    LiveTrialVerdict,
    LiveTurnRole,
    LiveViewEventType,
    RunCostState,
)
from simulate.tests.live_view_integration_helpers import (
    assert_cost_contract,
    assert_resume_plan_refused,
    assert_share_lifecycle,
    run_fake_guest_integration,
)

COVERED_SCRIPT = "multi_agent_handoffs"

pytestmark = pytest.mark.django_db(transaction=True)


def test_multi_agent_handoffs_worker_lanes_handoffs_and_subgoals(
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
        "type_stage": LiveStageType.CHAT.value,
        "connector": LiveAgentConnector.GITHUB.value,
        "provider": None,
        "multi_agent": True,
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

    key_0, _key_1, key_2 = result.execution_keys
    # Verify WS/REST scenario_turn events carry worker roles and explicit handoffs.
    turn_events = [
        event
        for event in result.rest_events
        if event["type"] == LiveViewEventType.SCENARIO_TURN.value
        and event["scenario_key"] == key_0
    ]
    assert len(turn_events) == 5
    worker_turns = [
        event
        for event in turn_events
        if event["payload"]["role"] == LiveTurnRole.WORKER.value
    ]
    assert [event["payload"]["participant"] for event in worker_turns] == [
        "Shipping Worker",
        "Billing Worker",
    ]
    handoffs = [
        event["payload"]["handoff"]
        for event in turn_events
        if event["payload"]["handoff"] is not None
    ]
    assert handoffs == [
        {"from": "Coordinator", "to": "Shipping Worker"},
        {"from": "Shipping Worker", "to": "Billing Worker"},
        {"from": "Billing Worker", "to": "Coordinator"},
    ]

    # Live pre-receipt evidence exposes all worker turns & handoffs; final exposes subgoals.
    trial_0_live = result.pre_receipt_trial_evidence[key_0]
    assert any(
        sample["final"] is False
        and len(sample["turns"]) == 5
        and any(
            turn["handoff"] == {"from": "Shipping Worker", "to": "Billing Worker"}
            for turn in sample["turns"]
        )
        for sample in trial_0_live
    )

    trial_0_final = result.final_trial_evidence[key_0]
    assert trial_0_final["final"] is True
    assert {goal["name"] for goal in trial_0_final["subgoals"]} == {
        "resolve_damaged_order",
        "schedule_replacement",
        "apply_credit",
    }

    trials_by_key = {
        trial["scenario_key"]: trial for trial in result.final_snapshot["trials"]
    }
    assert trials_by_key[key_2]["verdict"] == LiveTrialVerdict.FAILED.value
    trial_2_goals = {
        goal["name"]: goal["result"]
        for goal in result.final_trial_evidence[key_2]["subgoals"]
    }
    assert trial_2_goals == {
        "escalate_when_approval_required": LiveTrialSubGoalResult.FAILED.value,
        "require_manager_approval": LiveTrialSubGoalResult.PASSED.value,
    }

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
