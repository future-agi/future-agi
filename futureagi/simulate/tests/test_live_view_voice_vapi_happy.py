"""End-to-end backend integration test for fake-guest script `voice_vapi_happy`."""

from __future__ import annotations

import pytest
from django.test import override_settings

from simulate.constants.live_ended_reasons import FailureDomain, LiveEndedReasonCode
from simulate.constants.live_view import (
    LiveAgentConnector,
    LiveListenUnavailableReason,
    LiveRunStatus,
    LiveStageType,
    LiveTrialState,
    LiveTrialVerdict,
    LiveViewEventType,
)
from simulate.services.live_listen_cache import get_listen_url
from simulate.testing.fake_guest import EventType
from simulate.tests.live_view_integration_helpers import (
    assert_cost_contract,
    assert_no_listen_url_leak,
    assert_resume_plan_refused,
    assert_share_lifecycle,
    live_events_url,
    run_fake_guest_integration,
)

COVERED_SCRIPT = "voice_vapi_happy"

pytestmark = pytest.mark.django_db(transaction=True)


def test_voice_vapi_happy_full_live_view_integration(
    organization, user, workspace, auth_client, storage
):
    seen_running_listen_cached = False
    seen_grading_state = False

    def _on_after_post(path: str, payload: dict[str, object], snapshot: dict) -> None:
        nonlocal seen_running_listen_cached, seen_grading_state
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
                        and inner.get("scenario_key")
                        == snapshot["trials"][0]["scenario_key"]
                    ):
                        cached_url = get_listen_url(
                            execution_id=snapshot["run"]["test_execution_id"],
                            scenario_key=snapshot["trials"][0]["scenario_key"],
                        )
                        assert cached_url == inner["listen_url"]
                        seen_running_listen_cached = True
            if snapshot["run"]["counts"]["grading"] > 0:
                seen_grading_state = True

    result = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        critical_scenario_indices=(0, 1),
        on_after_post=_on_after_post,
    )

    assert len(result.observations) >= 200
    assert seen_running_listen_cached is True
    assert seen_grading_state is True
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

    # T2: pre-receipt live turns vs post-receipt authoritative evidence on Trial 0.
    trial_0_live_samples = result.pre_receipt_trial_evidence[key_0]
    assert any(
        sample["final"] is False and len(sample["turns"]) == 4
        for sample in trial_0_live_samples
    )
    trial_0_final = result.final_trial_evidence[key_0]
    assert trial_0_final["final"] is True
    assert len(trial_0_final["turns"]) == 4
    assert len(trial_0_final["subgoals"]) == 1
    assert trial_0_final["subgoals"][0]["name"] == "lookup_order_status"
    assert len(trial_0_final["evals"]) == 2
    assert trial_0_final["recording"] is not None

    # Scenario-filtered events endpoint returns only Trial 0 events and zero leaks.
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        filtered_resp = auth_client.get(
            live_events_url(result.execution.id),
            {"scenario_key": key_0, "limit": 200},
        )
        assert filtered_resp.status_code == 200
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

        assert_cost_contract(
            auth_client,
            result.execution.id,
            expect_not_in_total_substrings=("vapi",),
        )
        assert_resume_plan_refused(auth_client, result.execution.id)
        assert_share_lifecycle(
            auth_client,
            result.execution.id,
            expected_status=LiveRunStatus.COMPLETED.value,
            expected_counts=counts,
            forbidden_listen_urls=result.observed_listen_urls,
        )
