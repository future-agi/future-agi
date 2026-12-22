"""End-to-end backend integration test for fake-guest script `voice_stop_unconfirmed`."""

from __future__ import annotations

import pytest
from django.test import override_settings

from simulate.constants.live_view import LiveAgentConnector, LiveRunStatus, RunCostState
from simulate.models import HostedHarnessJob, RunStopRecord
from simulate.tests.live_view_integration_helpers import (
    assert_cost_contract,
    assert_resume_plan_resumable,
    assert_share_lifecycle,
    assert_stop_record_matches,
    run_fake_guest_integration,
)

COVERED_SCRIPT = "voice_stop_unconfirmed"

pytestmark = pytest.mark.django_db(transaction=True)


def test_voice_stop_unconfirmed_never_shows_stopped_and_preserves_unfinished(
    organization, user, workspace, auth_client, storage
):
    result = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        cancel_at_await=True,
    )

    assert result.report.rejected_events == ()
    assert result.job.state == HostedHarnessJob.State.CANCELED
    assert all(
        obs.snapshot["run"]["status"] != LiveRunStatus.STOPPED.value
        for obs in result.observations
    )

    final_run = result.final_snapshot["run"]
    assert final_run["status"] == LiveRunStatus.STOP_UNCONFIRMED.value
    assert final_run["counts"] == {
        "total": 4,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 1,
        "passed": 1,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 1,
        "not_started": 2,
    }

    assert_stop_record_matches(
        result.job,
        result.final_snapshot,
        expected_kind=RunStopRecord.Kind.PROVIDER.value,
        expected_status=RunStopRecord.Status.UNCONFIRMED.value,
        expected_confirmed_by=HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_OPEN.value,
        expected_provider="Vapi",
        expected_history_len=1,
    )

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        assert_cost_contract(
            auth_client,
            result.execution.id,
            expected_state=RunCostState.PROVISIONAL.value,
            expected_credits_total=0.0,
            expect_not_in_total_substrings=("vapi",),
        )
        assert_resume_plan_resumable(
            auth_client,
            result.execution.id,
            expected_finished_count=1,
            expected_unfinished_keys=result.execution_keys[1:],
        )
        assert_share_lifecycle(
            auth_client,
            result.execution.id,
            expected_status=LiveRunStatus.STOP_UNCONFIRMED.value,
            expected_counts=final_run["counts"],
            forbidden_listen_urls=result.observed_listen_urls,
        )


def test_github_code_agent_with_vapi_connector_resolves_provider_stop_kind_t9(
    organization, user, workspace, auth_client, storage
):
    result = run_fake_guest_integration(
        COVERED_SCRIPT,
        organization=organization,
        user=user,
        workspace=workspace,
        auth_client=auth_client,
        cancel_at_await=True,
        connector_override=LiveAgentConnector.VAPI.value,
        source_override={
            "kind": "github",
            "repository": "future-agi/voice-code-agent",
            "ref": "main",
        },
    )
    assert_stop_record_matches(
        result.job,
        result.final_snapshot,
        expected_kind=RunStopRecord.Kind.PROVIDER.value,
        expected_status=RunStopRecord.Status.UNCONFIRMED.value,
        expected_confirmed_by=HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_OPEN.value,
        expected_provider="Vapi",
        expected_history_len=1,
    )
