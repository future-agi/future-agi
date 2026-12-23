"""End-to-end backend integration test for fake-guest script `voice_vapi_happy`."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIClient

from simulate.constants.live_ended_reasons import FailureDomain, LiveEndedReasonCode
from simulate.constants.live_view import (
    CallMonitorProvider,
    LiveAgentConnector,
    LiveListenMode,
    LiveListenUnavailableReason,
    LiveRunStatus,
    LiveStageType,
    LiveTrialState,
    LiveTrialVerdict,
    LiveViewEventType,
    RunCostNotInTotalStatus,
    RunCostState,
)
from simulate.models import CallExecution
from simulate.services.live_listen_cache import get_listen_url
from simulate.testing.fake_guest import EventType
from simulate.testing.fake_guest.schema import TrialStep, TurnRole, TurnSpec
from simulate.tests.live_view_integration_helpers import (
    VirtualClock,
    assert_cost_contract,
    assert_no_listen_leak_in_logs,
    assert_no_listen_url_leak,
    assert_resume_plan_refused,
    assert_share_lifecycle,
    build_usage_record,
    capture_application_logs,
    create_cross_org_client,
    create_other_workspace_member_client,
    live_events_url,
    live_snapshot_url,
    live_trial_url,
    report_attempt_usage,
    run_fake_guest_integration,
    seal_attempt_cleanup_usage,
    seed_sim_plan_pricing,
)
from tfc.middleware.workspace_context import set_workspace_context

COVERED_SCRIPT = "voice_vapi_happy"

pytestmark = pytest.mark.django_db(transaction=True)

_LIVE_TRIAL_0_FIRST_TURN = (
    "Thanks for calling Customer Support. How can I help you today?"
)
_DISTINCT_RECEIPT_TURNS_TRIAL_0 = (
    TurnSpec(
        role=TurnRole.AGENT,
        participant="Support Agent",
        start_ms=0,
        end_ms=2100,
        text="RECEIPT AUTHORITATIVE: Welcome to Customer Support, verified line.",
    ),
    TurnSpec(
        role=TurnRole.CALLER,
        participant="Caller",
        start_ms=2300,
        end_ms=4900,
        text="RECEIPT AUTHORITATIVE: Checking order 1042 shipment.",
    ),
    TurnSpec(
        role=TurnRole.AGENT,
        participant="Support Agent",
        start_ms=5200,
        end_ms=8100,
        text="RECEIPT AUTHORITATIVE: Order 1042 is out for delivery today.",
    ),
    TurnSpec(
        role=TurnRole.CALLER,
        participant="Caller",
        start_ms=7900,
        end_ms=9600,
        text="RECEIPT AUTHORITATIVE: Thank you for confirming.",
    ),
)
_LATE_LIVE_TURN_TEXT = "STALE LATE LIVE TURN MUST NEVER OVERRIDE RECEIPT"


def test_voice_vapi_happy_full_live_view_integration(
    organization, user, workspace, auth_client, storage
):
    seed_sim_plan_pricing(organization=organization, voice_usd_per_min="0.025")
    clock = VirtualClock()
    anonymous_client = APIClient()
    cross_org_client = create_cross_org_client(name_prefix="vapi-cross-org")
    other_workspace_client = create_other_workspace_member_client(
        organization,
        name_prefix="vapi-other-ws",
    )
    set_workspace_context(workspace=workspace, organization=organization, user=user)

    seen_running_listen_cached = False
    seen_active_listen_authz = False
    seen_grading_state = False
    seen_late_turn_rejected_by_receipt = False
    seen_running_provisional_cost = False
    trial_0_usage_records: list[dict[str, object]] = []
    expected_trial_0_receipt_texts = [
        turn.text for turn in _DISTINCT_RECEIPT_TURNS_TRIAL_0
    ]

    def _on_after_post(path: str, payload: dict[str, object], snapshot: dict) -> None:
        nonlocal \
            seen_running_listen_cached, \
            seen_active_listen_authz, \
            seen_grading_state
        if path.endswith("/events/"):
            raw_events = payload.get("events")
            if isinstance(raw_events, list):
                for envelope in raw_events:
                    if not isinstance(envelope, dict):
                        continue
                    event_type = envelope.get("type")
                    inner = envelope.get("payload")
                    if (
                        event_type == str(EventType.CALL_MONITOR)
                        and isinstance(inner, dict)
                        and not seen_active_listen_authz
                    ):
                        scenario_key = inner.get("scenario_key")
                        expected_listen_url = inner.get("listen_url")
                        assert isinstance(scenario_key, str)
                        assert isinstance(expected_listen_url, str)
                        cached_url = get_listen_url(
                            execution_id=snapshot["run"]["test_execution_id"],
                            scenario_key=scenario_key,
                        )
                        assert cached_url == expected_listen_url
                        seen_running_listen_cached = True

                        trial_row = next(
                            trial
                            for trial in snapshot["trials"]
                            if trial["scenario_key"] == scenario_key
                        )
                        assert snapshot["run"]["listen_live"]["available"] is True
                        trial_endpoint = live_trial_url(
                            snapshot["run"]["test_execution_id"],
                            trial_row["call_execution_id"],
                        )

                        member_response = auth_client.get(trial_endpoint)
                        assert member_response.status_code == status.HTTP_200_OK
                        assert member_response["Cache-Control"] == "no-store"
                        member_evidence = member_response.json()
                        assert member_evidence["final"] is False
                        assert member_evidence["listen"] == {
                            "available": True,
                            "mode": LiveListenMode.VAPI_WS.value,
                            "provider": CallMonitorProvider.VAPI.value,
                            "url": expected_listen_url,
                            "livekit_url": None,
                            "livekit_token": None,
                            "expires_at": inner.get("expires_at"),
                            "reason": None,
                        }

                        anon_response = anonymous_client.get(trial_endpoint)
                        assert anon_response.status_code == status.HTTP_401_UNAUTHORIZED
                        assert_no_listen_url_leak(
                            anon_response.content.decode("utf-8"),
                            forbidden_urls=[expected_listen_url],
                            surface="anonymous GET /live/trials/{id}/",
                        )

                        cross_org_response = cross_org_client.get(trial_endpoint)
                        assert (
                            cross_org_response.status_code == status.HTTP_404_NOT_FOUND
                        )
                        assert_no_listen_url_leak(
                            cross_org_response.content.decode("utf-8"),
                            forbidden_urls=[expected_listen_url],
                            surface="cross-org GET /live/trials/{id}/",
                        )

                        other_ws_response = other_workspace_client.get(trial_endpoint)
                        assert (
                            other_ws_response.status_code == status.HTTP_404_NOT_FOUND
                        )
                        assert_no_listen_url_leak(
                            other_ws_response.content.decode("utf-8"),
                            forbidden_urls=[expected_listen_url],
                            surface="other-workspace GET /live/trials/{id}/",
                        )

                        set_workspace_context(
                            workspace=workspace,
                            organization=organization,
                            user=user,
                        )
                        seen_active_listen_authz = True
            if snapshot["run"]["counts"]["grading"] > 0:
                seen_grading_state = True

    def _on_step_complete(_step_index: int, step, snapshot: dict, replayer) -> None:
        nonlocal seen_late_turn_rejected_by_receipt, seen_running_provisional_cost
        if isinstance(step, TrialStep) and step.trial_ref == 0:
            scenario_key_0 = replayer._target(0).scenario_key
            execution_id = snapshot["run"]["test_execution_id"]
            trial_0_row = next(
                trial
                for trial in snapshot["trials"]
                if trial["scenario_key"] == scenario_key_0
            )
            call_0_id = trial_0_row["call_execution_id"]

            # T2: post-receipt evidence returns the distinct receipt transcript text.
            post_receipt_resp = auth_client.get(live_trial_url(execution_id, call_0_id))
            assert post_receipt_resp.status_code == status.HTTP_200_OK
            post_receipt_evidence = post_receipt_resp.json()
            assert post_receipt_evidence["final"] is True
            assert [
                turn["text"] for turn in post_receipt_evidence["turns"]
            ] == expected_trial_0_receipt_texts
            assert post_receipt_evidence["listen"]["available"] is False
            assert post_receipt_evidence["listen"]["url"] is None
            assert (
                post_receipt_evidence["listen"]["reason"]
                == LiveListenUnavailableReason.CALL_ENDED.value
            )

            # T2: emit a late live scenario_turn after receipt and assert trial stays terminal
            # with authoritative receipt transcript unchanged.
            replayer.emit_late_live_turn(
                scenario_key=scenario_key_0,
                turn_index=99,
                text=_LATE_LIVE_TURN_TEXT,
            )
            after_late_snapshot = auth_client.get(
                live_snapshot_url(execution_id)
            ).json()
            after_late_row = next(
                trial
                for trial in after_late_snapshot["trials"]
                if trial["scenario_key"] == scenario_key_0
            )
            assert after_late_row["state"] == LiveTrialState.DONE.value
            assert after_late_row["verdict"] == LiveTrialVerdict.PASSED.value

            after_late_evidence = auth_client.get(
                live_trial_url(execution_id, call_0_id)
            ).json()
            assert after_late_evidence["final"] is True
            assert [
                turn["text"] for turn in after_late_evidence["turns"]
            ] == expected_trial_0_receipt_texts
            assert all(
                _LATE_LIVE_TURN_TEXT not in turn["text"]
                for turn in after_late_evidence["turns"]
            )
            seen_late_turn_rejected_by_receipt = True

            # T22: mid-run nonzero usage reports provisional state with exact credits.
            trial_0_usage_records.append(
                build_usage_record(
                    action="voice_call",
                    execution_key=scenario_key_0,
                    amount=2.0,
                    occurred_at=clock.now,
                )
            )
            report_attempt_usage(replayer.current_attempt, trial_0_usage_records)
            running_cost = assert_cost_contract(
                auth_client,
                execution_id,
                expected_state=RunCostState.PROVISIONAL.value,
                expected_credits_total=5.0,
                expected_final_reason_substring="in progress",
                expect_not_in_total_substrings=("vapi",),
            )
            assert running_cost["by_action"] == [
                {
                    "action": "voice_call",
                    "quantity": 2.0,
                    "unit": "minutes",
                    "rate": 2.5,
                    "credits": 5.0,
                    "share": 1.0,
                }
            ]
            seen_running_provisional_cost = True

    result = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        clock=clock,
        critical_scenario_indices=(0, 1),
        on_after_post=_on_after_post,
        on_step_complete=_on_step_complete,
        receipt_transcript_overrides={0: _DISTINCT_RECEIPT_TURNS_TRIAL_0},
        strip_target_cost_trial_refs=(0,),
    )

    assert len(result.observations) >= 200
    assert seen_running_listen_cached is True
    assert seen_active_listen_authz is True
    assert seen_grading_state is True
    assert seen_late_turn_rejected_by_receipt is True
    assert seen_running_provisional_cost is True
    assert result.report.rejected_events == ()
    assert result.report.receipts_sent == 52
    assert len(result.observed_listen_urls) == 52

    # Initial snapshot was queued with all 52 trials queued.
    assert result.initial_snapshot["run"]["status"] == LiveRunStatus.QUEUED.value
    assert result.initial_snapshot["run"]["counts"]["queued"] == 52
    assert result.initial_snapshot["run"]["counts"]["total"] == 52

    # Final snapshot: completed with all 52 trials done and T1/critical counts exact.
    final_run = result.final_snapshot["run"]
    assert final_run["status"] == LiveRunStatus.COMPLETED.value
    assert final_run["ended_at"] is not None
    assert final_run["last_event_at"] is not None
    assert final_run["pause"] is None
    assert final_run["stop"] is None
    assert final_run["stops"] == []
    assert final_run["agent"] == {
        "type_stage": LiveStageType.CALL.value,
        "connector": LiveAgentConnector.VAPI.value,
        "provider": LiveAgentConnector.VAPI.value,
        "multi_agent": False,
    }
    assert final_run["listen_live"]["available"] is False
    assert (
        final_run["listen_live"]["reason"]
        == LiveListenUnavailableReason.CALL_ENDED.value
    )

    counts = final_run["counts"]
    assert counts == {
        "total": 52,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 51,
        "passed": 44,
        "failed": 6,
        "not_scored": 1,
        "interrupted": 1,
        "not_started": 0,
    }

    assert final_run["critical"] == {"total": 2, "passed": 1, "failed": 1}

    key_0, key_1, key_2, key_3 = result.execution_keys[:4]
    trials_by_key = {
        trial["scenario_key"]: trial for trial in result.final_snapshot["trials"]
    }
    # Trial 0 passed; listen URL cleared from cache after receipt (T17).
    assert trials_by_key[key_0]["state"] == LiveTrialState.DONE.value
    assert trials_by_key[key_0]["verdict"] == LiveTrialVerdict.PASSED.value
    assert get_listen_url(execution_id=result.execution.id, scenario_key=key_0) is None

    # Trial 1 failed against agent.
    assert trials_by_key[key_1]["state"] == LiveTrialState.DONE.value
    assert trials_by_key[key_1]["verdict"] == LiveTrialVerdict.FAILED.value

    # Trial 2 has inconclusive subgoal -> done with unmeasured verdict (counted in not_scored).
    assert trials_by_key[key_2]["state"] == LiveTrialState.DONE.value
    assert trials_by_key[key_2]["verdict"] == LiveTrialVerdict.UNMEASURED.value

    # Trial 3 errored with simulator_stalled -> interrupted (not counted as agent failure).
    trial_3 = trials_by_key[key_3]
    assert trial_3["state"] == LiveTrialState.INTERRUPTED.value
    assert trial_3["verdict"] is None
    assert (
        trial_3["ended_reason"]["code"] == LiveEndedReasonCode.SIMULATOR_STALLED.value
    )
    assert trial_3["ended_reason"]["domain"] == FailureDomain.SIMULATOR.value

    # T2: pre-receipt live turns contained live text; post-receipt evidence returns distinct receipt text.
    trial_0_live_samples = result.pre_receipt_trial_evidence[key_0]
    assert any(
        sample["final"] is False
        and len(sample["turns"]) == 4
        and sample["turns"][0]["text"] == _LIVE_TRIAL_0_FIRST_TURN
        for sample in trial_0_live_samples
    )
    assert all(
        all("RECEIPT AUTHORITATIVE" not in turn["text"] for turn in sample["turns"])
        for sample in trial_0_live_samples
    )
    trial_0_final = result.final_trial_evidence[key_0]
    assert trial_0_final["final"] is True
    assert [
        turn["text"] for turn in trial_0_final["turns"]
    ] == expected_trial_0_receipt_texts
    assert len(trial_0_final["subgoals"]) == 1
    assert trial_0_final["subgoals"][0]["name"] == "lookup_order_status"
    assert len(trial_0_final["evals"]) == 2
    assert trial_0_final["recording"] is not None

    # Scenario-filtered events, T22 provisional -> final lifecycle, and share checks.
    with (
        override_settings(SIMULATE_LIVE_VIEW_ENABLED=True),
        capture_application_logs() as post_replay_logs,
    ):
        filtered_resp = auth_client.get(
            live_events_url(result.execution.id),
            {"scenario_key": key_0, "limit": 200},
        )
        assert filtered_resp.status_code == status.HTTP_200_OK
        filtered_events = filtered_resp.json()["events"]
        assert len(filtered_events) >= 7
        assert all(event["scenario_key"] == key_0 for event in filtered_events)
        assert LiveViewEventType.CALL_MONITOR.value in {
            event["type"] for event in filtered_events
        }
        assert_no_listen_url_leak(
            filtered_events,
            forbidden_urls=result.observed_listen_urls,
            surface=f"GET /live/events/?scenario_key={key_0}",
        )

        # Extend usage report with trial 1 (4.0 min -> +10.0 credits = 15.0 total).
        all_usage_records = [
            *trial_0_usage_records,
            build_usage_record(
                action="voice_call",
                execution_key=key_1,
                amount=4.0,
                occurred_at=clock.now,
            ),
        ]
        report_attempt_usage(result.attempt, all_usage_records)

        # Completed & cleaned up, but NOT yet sealed -> still provisional.
        unsealed_cost = assert_cost_contract(
            auth_client,
            result.execution.id,
            expected_state=RunCostState.PROVISIONAL.value,
            expected_credits_total=15.0,
            expected_final_reason_substring="usage seal",
            expect_not_in_total_substrings=("vapi",),
        )
        assert unsealed_cost["by_action"] == [
            {
                "action": "voice_call",
                "quantity": 6.0,
                "unit": "minutes",
                "rate": 2.5,
                "credits": 15.0,
                "share": 1.0,
            }
        ]

        # Seal cleanup receipt while trial 0 Vapi provider cost is still pending -> stays provisional.
        seal_attempt_cleanup_usage(
            result.attempt,
            sealed_at=clock.now + timedelta(minutes=2),
        )
        provider_pending_cost = assert_cost_contract(
            auth_client,
            result.execution.id,
            expected_state=RunCostState.PROVISIONAL.value,
            expected_credits_total=15.0,
            expected_final_reason_substring="vapi",
            expect_not_in_total_substrings=("vapi",),
        )
        vapi_pending_row = next(
            row
            for row in provider_pending_cost["not_in_total"]
            if "vapi" in row["item"].lower()
        )
        assert vapi_pending_row["status"] == RunCostNotInTotalStatus.PENDING.value
        assert vapi_pending_row["amount"] == 3.03
        assert vapi_pending_row["currency"] == "USD"

        # Once Vapi reports trial 0 cost (8 cents) -> flips to final with settled total $3.11.
        trial_0_call = CallExecution.no_workspace_objects.get(
            id=result.call_ids_by_key[key_0]
        )
        trial_0_call.customer_cost_cents = 8
        trial_0_call.save(update_fields=["customer_cost_cents", "updated_at"])

        final_cost = assert_cost_contract(
            auth_client,
            result.execution.id,
            expected_state=RunCostState.FINAL.value,
            expected_credits_total=15.0,
            expected_final_reason_substring="vapi",
            expect_not_in_total_substrings=("vapi",),
        )
        assert final_cost["by_action"] == [
            {
                "action": "voice_call",
                "quantity": 6.0,
                "unit": "minutes",
                "rate": 2.5,
                "credits": 15.0,
                "share": 1.0,
            }
        ]
        vapi_settled_row = next(
            row for row in final_cost["not_in_total"] if "vapi" in row["item"].lower()
        )
        assert (
            vapi_settled_row["status"]
            == RunCostNotInTotalStatus.BILLED_BY_PROVIDER.value
        )
        assert vapi_settled_row["amount"] == 3.11
        assert vapi_settled_row["currency"] == "USD"
        assert any(row["event"] == "Usage sealed" for row in final_cost["history"])

        assert_resume_plan_refused(auth_client, result.execution.id)
        assert_share_lifecycle(
            auth_client,
            result.execution.id,
            expected_status=LiveRunStatus.COMPLETED.value,
            expected_counts=counts,
            forbidden_listen_urls=result.observed_listen_urls,
        )
        assert_no_listen_leak_in_logs(
            post_replay_logs,
            forbidden_secrets=result.observed_listen_urls,
            surface="post-replay application logs (voice_vapi_happy)",
        )
