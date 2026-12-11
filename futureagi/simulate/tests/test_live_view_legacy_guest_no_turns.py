"""End-to-end backend integration test for fake-guest script `legacy_guest_no_turns`."""

from __future__ import annotations

import uuid

import pytest
from django.test import override_settings

from simulate.constants.live_view import (
    LiveRunStatus,
    LiveTrialState,
    LiveTrialVerdict,
    LiveViewEventType,
    RunCostState,
)
from simulate.services.canonical_json import canonical_digest
from simulate.services.hosted_harness_ingestion import ingest_event_batch
from simulate.testing.fake_guest.schema import EventStep
from simulate.tests.live_view_integration_helpers import (
    assert_cost_contract,
    assert_resume_plan_refused,
    assert_share_lifecycle,
    run_fake_guest_integration,
)

COVERED_SCRIPT = "legacy_guest_no_turns"

pytestmark = pytest.mark.django_db(transaction=True)


def test_legacy_guest_no_turns_renders_trial_level_live_view_t5(
    organization, user, workspace, auth_client, storage
):
    unknown_event_rejected = False

    def _on_step_complete(step_index: int, step, _snapshot: dict, replayer) -> None:
        nonlocal unknown_event_rejected
        if (
            not unknown_event_rejected
            and step_index == 0
            and isinstance(step, EventStep)
        ):
            # T4: unknown future event type is rejected per event while run continues.
            replayer._sequence += 1
            unknown_payload = {"metric": "future_signal", "value": 1}
            response = ingest_event_batch(
                replayer.current_attempt,
                [
                    {
                        "event_id": f"evt_unknown_{uuid.uuid4().hex}",
                        "job_id": str(replayer._job.id),
                        "attempt_id": str(replayer.current_attempt.id),
                        "attempt_number": replayer.current_attempt.attempt_number,
                        "sequence": replayer._sequence,
                        "emitted_at": replayer._clock.now.isoformat().replace(
                            "+00:00", "Z"
                        ),
                        "stage": "running",
                        "type": "future_v2_signal",
                        "payload": unknown_payload,
                        "digest": canonical_digest(unknown_payload),
                    }
                ],
            )
            assert len(response["rejected"]) == 1
            assert response["rejected"][0]["code"] == "event_type_unknown"
            unknown_event_rejected = True

    result = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        on_step_complete=_on_step_complete,
    )

    assert unknown_event_rejected is True
    assert result.report.rejected_events == ()
    assert result.report.receipts_sent == 3

    event_types = {item["type"] for item in result.rest_events}
    assert LiveViewEventType.SCENARIO_TURN.value not in event_types
    assert LiveViewEventType.SCENARIO_GRADING.value not in event_types
    assert LiveViewEventType.HEARTBEAT.value not in event_types
    assert "future_v2_signal" not in event_types
    assert LiveViewEventType.SCENARIO_STARTED.value in event_types
    assert LiveViewEventType.TERMINAL.value in event_types

    for scenario_key in result.execution_keys:
        assert all(
            sample["turns"] == [] and sample["final"] is False
            for sample in result.pre_receipt_trial_evidence[scenario_key]
        )
        final_evidence = result.final_trial_evidence[scenario_key]
        assert final_evidence["final"] is True
        assert final_evidence["turns"] == []
        assert len(final_evidence["subgoals"]) == 1

    final_run = result.final_snapshot["run"]
    assert final_run["status"] == LiveRunStatus.COMPLETED.value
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
    assert all(
        trial["turn_count"] == 0 and trial["state"] == LiveTrialState.DONE.value
        for trial in result.final_snapshot["trials"]
    )
    trials_by_key = {
        trial["scenario_key"]: trial for trial in result.final_snapshot["trials"]
    }
    assert (
        trials_by_key[result.execution_keys[2]]["verdict"]
        == LiveTrialVerdict.FAILED.value
    )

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
