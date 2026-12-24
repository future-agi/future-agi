"""End-to-end backend integration test for fake-guest script `voice_provider_429`."""

from __future__ import annotations

import pytest
from django.test import override_settings

from simulate.constants.live_view import (
    LiveAgentConnector,
    LiveRunStatus,
    LiveStageType,
    LiveViewEventType,
    RunCostState,
)
from simulate.testing.fake_guest.schema import DelayStep, EventStep
from simulate.tests.live_view_integration_helpers import (
    assert_cost_contract,
    assert_resume_plan_refused,
    assert_share_lifecycle,
    run_fake_guest_integration,
)

COVERED_SCRIPT = "voice_provider_429"

pytestmark = pytest.mark.django_db(transaction=True)


def test_voice_provider_429_pause_resume_and_invariants(
    organization, user, workspace, auth_client, storage
):
    pause_seen_on_event = False
    pause_held_during_delay = False
    pause_cleared_on_resume = False

    def _on_step_complete(_step_index: int, step, snapshot: dict, _replayer) -> None:
        nonlocal pause_seen_on_event, pause_held_during_delay, pause_cleared_on_resume
        if (
            isinstance(step, EventStep)
            and step.event_type == LiveViewEventType.PROVIDER_PAUSED.value
        ):
            pause = snapshot["run"]["pause"]
            assert pause is not None
            assert pause["provider"] == "vapi"
            assert pause["status_code"] == 429
            assert pause["retry_after_s"] == 12
            assert snapshot["run"]["counts"]["failed"] == 0
            pause_seen_on_event = True
        elif isinstance(step, DelayStep):
            assert snapshot["run"]["pause"] is not None
            assert snapshot["run"]["counts"]["failed"] == 0
            pause_held_during_delay = True
        elif (
            isinstance(step, EventStep)
            and step.event_type == LiveViewEventType.PROVIDER_RESUMED.value
        ):
            assert snapshot["run"]["pause"] is None
            assert snapshot["run"]["counts"]["failed"] == 0
            pause_cleared_on_resume = True

    result = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        on_step_complete=_on_step_complete,
    )

    assert pause_seen_on_event is True
    assert pause_held_during_delay is True
    assert pause_cleared_on_resume is True
    assert result.report.rejected_events == ()

    # Log event must be excluded from both REST events and WS frames while pause/resume arrive.
    rest_types = [item["type"] for item in result.rest_events]
    assert LiveViewEventType.PROVIDER_PAUSED.value in rest_types
    assert LiveViewEventType.PROVIDER_RESUMED.value in rest_types
    assert LiveViewEventType.SCENARIO_RETRIED.value in rest_types
    assert "log" not in rest_types

    # Never counted any trial as failed across the entire run (T14).
    assert all(
        obs.snapshot["run"]["counts"]["failed"] == 0 for obs in result.observations
    )

    final_run = result.final_snapshot["run"]
    assert final_run["status"] == LiveRunStatus.COMPLETED.value
    assert final_run["pause"] is None
    assert final_run["agent"] == {
        "type_stage": LiveStageType.CALL.value,
        "connector": LiveAgentConnector.VAPI.value,
        "provider": LiveAgentConnector.VAPI.value,
        "multi_agent": False,
    }
    assert final_run["counts"] == {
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

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        assert_cost_contract(
            auth_client,
            result.execution.id,
            expected_state=RunCostState.PROVISIONAL.value,
            expected_credits_total=0.0,
            expect_not_in_total_substrings=("vapi",),
        )
        assert_resume_plan_refused(auth_client, result.execution.id)
        assert_share_lifecycle(
            auth_client,
            result.execution.id,
            expected_status=LiveRunStatus.COMPLETED.value,
            expected_counts=final_run["counts"],
            forbidden_listen_urls=result.observed_listen_urls,
        )
