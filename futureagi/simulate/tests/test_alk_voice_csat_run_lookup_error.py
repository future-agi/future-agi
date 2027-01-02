"""Unit tests for voice CSAT run-lookup error handling."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError

from simulate.models.test_execution import CallExecution
from simulate.services.scoring_status import REASON_CSAT_NO_EVIDENCE
from simulate.tasks import alk_sim


def _voice_call(
    *,
    recording_url: str | None = "https://cdn.example.com/audio.wav",
    transcript: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        test_execution_id=uuid.uuid4(),
        test_execution=SimpleNamespace(
            run_test_id=uuid.uuid4(),
            run_test=SimpleNamespace(
                organization_id=uuid.uuid4(),
                workspace_id=uuid.uuid4(),
            ),
        ),
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        recording_url=recording_url,
        overall_score=None,
        conversation_metrics_data={},
        call_metadata={"harness_scenario_key": "voice-1"},
        save=MagicMock(),
        _transcript=transcript,
    )


@pytest.mark.unit
def test_failed_run_lookup_on_last_attempt_marks_csat_failed_and_settles_run() -> None:
    call = _voice_call()
    qs = MagicMock()
    qs.get.return_value = call
    set_state = MagicMock()
    settle_run = MagicMock()

    with (
        patch("simulate.tasks.alk_sim.close_old_connections"),
        patch.object(alk_sim, "_is_hosted_call", return_value=False),
        patch.object(CallExecution.objects, "select_related", return_value=qs),
        patch.object(alk_sim, "call_errored", return_value=False),
        patch.object(alk_sim, "_build_transcript_text", return_value=""),
        patch.object(
            alk_sim,
            "call_recordings_kept",
            side_effect=OperationalError("db lookup failed"),
        ),
        patch.object(alk_sim, "_is_last_attempt", return_value=True),
        patch.object(alk_sim, "_set_csat_state", set_state),
        patch.object(alk_sim, "settle_run", settle_run),
    ):
        with pytest.raises(OperationalError, match="db lookup failed"):
            alk_sim.calculate_alk_voice_csat_score._original_func(str(call.id))

    assert set_state.call_args_list[0].args == (call, "running")
    assert set_state.call_args_list[1].args == (call, "failed", "db lookup failed")
    settle_run.assert_called_once_with(call.test_execution_id)


@pytest.mark.unit
def test_failed_run_lookup_on_retryable_attempt_keeps_running_without_settling() -> (
    None
):
    call = _voice_call()
    qs = MagicMock()
    qs.get.return_value = call
    set_state = MagicMock()
    settle_run = MagicMock()

    with (
        patch("simulate.tasks.alk_sim.close_old_connections"),
        patch.object(alk_sim, "_is_hosted_call", return_value=False),
        patch.object(CallExecution.objects, "select_related", return_value=qs),
        patch.object(alk_sim, "call_errored", return_value=False),
        patch.object(alk_sim, "_build_transcript_text", return_value=""),
        patch.object(
            alk_sim,
            "call_recordings_kept",
            side_effect=OperationalError("temporary db glitch"),
        ),
        patch.object(alk_sim, "_is_last_attempt", return_value=False),
        patch.object(alk_sim, "_set_csat_state", set_state),
        patch.object(alk_sim, "settle_run", settle_run),
    ):
        with pytest.raises(OperationalError, match="temporary db glitch"):
            alk_sim.calculate_alk_voice_csat_score._original_func(str(call.id))

    set_state.assert_called_once_with(call, "running")
    settle_run.assert_not_called()


@pytest.mark.unit
def test_run_without_recordings_kept_skips_when_no_transcript() -> None:
    call = _voice_call()
    qs = MagicMock()
    qs.get.return_value = call
    set_state = MagicMock()
    settle_run = MagicMock()
    score_rec = MagicMock()

    with (
        patch("simulate.tasks.alk_sim.close_old_connections"),
        patch.object(alk_sim, "_is_hosted_call", return_value=False),
        patch.object(CallExecution.objects, "select_related", return_value=qs),
        patch.object(alk_sim, "call_errored", return_value=False),
        patch.object(alk_sim, "_build_transcript_text", return_value=""),
        patch.object(alk_sim, "call_recordings_kept", return_value=False),
        patch.object(alk_sim, "_score_from_recording", score_rec),
        patch.object(alk_sim, "_set_csat_state", set_state),
        patch.object(alk_sim, "settle_run", settle_run),
    ):
        alk_sim.calculate_alk_voice_csat_score._original_func(str(call.id))

    score_rec.assert_not_called()
    assert set_state.call_args_list[-1].args == (
        call,
        "skipped",
        REASON_CSAT_NO_EVIDENCE,
    )
    settle_run.assert_called_once_with(call.test_execution_id)
