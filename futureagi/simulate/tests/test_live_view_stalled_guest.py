"""End-to-end backend integration test for fake-guest script `stalled_guest`."""

from __future__ import annotations

import pytest
from django.test import override_settings
from django.utils.dateparse import parse_datetime

from simulate.constants.live_view import LiveRunStatus, LiveViewEventType, RunCostState
from simulate.models import HostedHarnessAttempt
from simulate.selectors.live_run import invalidate_live_run_snapshot
from simulate.testing.fake_guest.schema import DelayStep, EventStep
from simulate.tests.live_view_integration_helpers import (
    assert_cost_contract,
    assert_resume_plan_refused,
    assert_share_lifecycle,
    live_snapshot_url,
    run_fake_guest_integration,
)

COVERED_SCRIPT = "stalled_guest"

pytestmark = pytest.mark.django_db(transaction=True)


def test_stalled_guest_last_event_at_ignores_poll_writes_and_clears_on_heartbeat(
    organization, user, workspace, auth_client, storage
):
    stalled_verified = False
    cleared_verified = False
    stalled_last_event_at: str | None = None

    def _on_step_complete(_step_index: int, step, snapshot: dict, replayer) -> None:
        nonlocal stalled_verified, cleared_verified, stalled_last_event_at
        if isinstance(step, DelayStep):
            assert snapshot["run"]["status"] == LiveRunStatus.RUNNING.value
            last_event_str = snapshot["run"]["last_event_at"]
            server_now_dt = parse_datetime(snapshot["server_now"])
            last_event_dt = parse_datetime(last_event_str)
            assert server_now_dt is not None and last_event_dt is not None
            silence_seconds = (server_now_dt - last_event_dt).total_seconds()
            assert silence_seconds >= 30.0

            # T3: simulate a platform 15s poll write touching heartbeat_at only.
            attempt = replayer.current_attempt
            HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
                heartbeat_at=server_now_dt
            )
            invalidate_live_run_snapshot(replayer._job.test_execution_id)
            after_poll = auth_client.get(
                live_snapshot_url(replayer._job.test_execution_id)
            )
            assert after_poll.status_code == 200
            after_poll_data = after_poll.json()
            assert after_poll_data["run"]["last_event_at"] == last_event_str
            stalled_last_event_at = last_event_str
            stalled_verified = True
        elif (
            stalled_verified
            and not cleared_verified
            and isinstance(step, EventStep)
            and step.event_type == LiveViewEventType.HEARTBEAT.value
        ):
            resumed_last_event_str = snapshot["run"]["last_event_at"]
            assert resumed_last_event_str != stalled_last_event_at
            server_now_dt = parse_datetime(snapshot["server_now"])
            resumed_dt = parse_datetime(resumed_last_event_str)
            assert server_now_dt is not None and resumed_dt is not None
            assert (server_now_dt - resumed_dt).total_seconds() < 15.0
            cleared_verified = True

    result = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        on_step_complete=_on_step_complete,
    )

    assert stalled_verified is True
    assert cleared_verified is True
    assert result.report.max_event_gap_s >= 30.0
    assert result.report.rejected_events == ()

    final_run = result.final_snapshot["run"]
    assert final_run["status"] == LiveRunStatus.COMPLETED.value
    assert final_run["counts"] == {
        "total": 3,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 3,
        "passed": 3,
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
