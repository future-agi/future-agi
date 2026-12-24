"""End-to-end backend integration test for fake-guest script `chat_code_agent_happy`."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.test import override_settings
from rest_framework import status

from simulate.constants.live_view import (
    LiveAgentConnector,
    LiveListenUnavailableReason,
    LiveRunStatus,
    LiveStageType,
    LiveToolCallStatus,
    LiveTrialState,
    LiveTrialSubGoalResult,
    LiveTrialVerdict,
    RunCostState,
)
from simulate.testing.fake_guest.schema import TrialStep, TurnRole, TurnSpec
from simulate.tests.live_view_integration_helpers import (
    VirtualClock,
    assert_cost_contract,
    assert_resume_plan_refused,
    assert_share_lifecycle,
    build_usage_record,
    live_snapshot_url,
    live_trial_url,
    report_attempt_usage,
    run_fake_guest_integration,
    seal_attempt_cleanup_usage,
    seed_sim_plan_pricing,
)

COVERED_SCRIPT = "chat_code_agent_happy"

pytestmark = pytest.mark.django_db(transaction=True)

_DISTINCT_CHAT_RECEIPT_TURNS_TRIAL_0 = (
    TurnSpec(
        role=TurnRole.CALLER,
        participant="Customer",
        start_ms=0,
        end_ms=200,
        text="CHAT RECEIPT AUTHORITATIVE: Please inspect invoice INV-402.",
    ),
    TurnSpec(
        role=TurnRole.AGENT,
        participant="Code Agent",
        start_ms=300,
        end_ms=1100,
        text="CHAT RECEIPT AUTHORITATIVE: Invoice INV-402 paid in full.",
    ),
)
_LATE_CHAT_TURN_TEXT = "STALE LATE CHAT TURN MUST NOT OVERRIDE RECEIPT"


def test_chat_code_agent_happy_tool_calls_failure_and_invariants(
    organization, user, workspace, auth_client, storage
):
    seed_sim_plan_pricing(organization=organization, text_usd_per_token="0.00001")
    clock = VirtualClock()
    expected_receipt_texts = [
        turn.text for turn in _DISTINCT_CHAT_RECEIPT_TURNS_TRIAL_0
    ]
    seen_late_chat_turn_ignored = False

    def _on_step_complete(_step_index: int, step, snapshot: dict, replayer) -> None:
        nonlocal seen_late_chat_turn_ignored
        if isinstance(step, TrialStep) and step.trial_ref == 0:
            scenario_key_0 = replayer._target(0).scenario_key
            execution_id = snapshot["run"]["test_execution_id"]
            trial_0_row = next(
                trial
                for trial in snapshot["trials"]
                if trial["scenario_key"] == scenario_key_0
            )
            call_0_id = trial_0_row["call_execution_id"]

            assert trial_0_row["state"] == LiveTrialState.DONE.value
            assert trial_0_row["verdict"] == LiveTrialVerdict.PASSED.value
            post_receipt_resp = auth_client.get(live_trial_url(execution_id, call_0_id))
            assert post_receipt_resp.status_code == status.HTTP_200_OK
            assert post_receipt_resp["Cache-Control"] == "no-store"
            post_receipt_evidence = post_receipt_resp.json()
            assert post_receipt_evidence["final"] is True
            assert [
                turn["text"] for turn in post_receipt_evidence["turns"]
            ] == expected_receipt_texts

            replayer.emit_late_live_turn(
                scenario_key=scenario_key_0,
                turn_index=99,
                text=_LATE_CHAT_TURN_TEXT,
                participant="Code Agent",
            )
            after_snapshot = auth_client.get(live_snapshot_url(execution_id)).json()
            after_row = next(
                trial
                for trial in after_snapshot["trials"]
                if trial["scenario_key"] == scenario_key_0
            )
            assert after_row["state"] == LiveTrialState.DONE.value
            assert after_row["verdict"] == LiveTrialVerdict.PASSED.value

            evidence_resp = auth_client.get(live_trial_url(execution_id, call_0_id))
            assert evidence_resp.status_code == status.HTTP_200_OK
            evidence = evidence_resp.json()
            assert evidence["final"] is True
            assert [
                turn["text"] for turn in evidence["turns"]
            ] == expected_receipt_texts
            assert all(
                _LATE_CHAT_TURN_TEXT not in turn["text"] for turn in evidence["turns"]
            )
            seen_late_chat_turn_ignored = True

    result = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        clock=clock,
        on_step_complete=_on_step_complete,
        receipt_transcript_overrides={0: _DISTINCT_CHAT_RECEIPT_TURNS_TRIAL_0},
    )

    assert seen_late_chat_turn_ignored is True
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

    # Pre-receipt live evidence includes inline tool calls and live text (not receipt override).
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
    assert all(
        all(
            "CHAT RECEIPT AUTHORITATIVE" not in turn["text"] for turn in sample["turns"]
        )
        for sample in trial_0_live
    )
    trial_0_final = result.final_trial_evidence[key_0]
    assert trial_0_final["final"] is True
    assert [turn["text"] for turn in trial_0_final["turns"]] == expected_receipt_texts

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

    report_attempt_usage(
        result.attempt,
        [
            build_usage_record(
                action="text_call",
                execution_key=key_0,
                amount=3000,
                occurred_at=clock.now,
            ),
            build_usage_record(
                action="text_call",
                execution_key=key_3,
                amount=1000,
                occurred_at=clock.now,
            ),
        ],
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        assert_cost_contract(
            auth_client,
            result.execution.id,
            expected_state=RunCostState.PROVISIONAL.value,
            expected_credits_total=4.0,
            expected_final_reason_substring="usage seal",
        )
        seal_attempt_cleanup_usage(
            result.attempt,
            sealed_at=clock.now + timedelta(seconds=30),
        )
        final_cost = assert_cost_contract(
            auth_client,
            result.execution.id,
            expected_state=RunCostState.FINAL.value,
            expected_credits_total=4.0,
            expected_final_reason_substring="sealed",
        )
        assert final_cost["by_action"] == [
            {
                "action": "text_call",
                "quantity": 4000.0,
                "unit": "tokens",
                "rate": 0.001,
                "credits": 4.0,
                "share": 1.0,
            }
        ]
        assert_resume_plan_refused(auth_client, result.execution.id)
        assert_share_lifecycle(
            auth_client,
            result.execution.id,
            expected_status=LiveRunStatus.COMPLETED.value,
            expected_counts=final_run["counts"],
        )
