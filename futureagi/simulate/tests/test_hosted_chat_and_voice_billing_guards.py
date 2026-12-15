"""Tests for hosted chat execution guards, reserved metadata keys, and voice/ALK billing."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.models.hosted_harness import HostedHarnessJob
from simulate.models.run_test import CreateCallExecution, RunTest
from simulate.services.alk_simulate_ingestion import (
    HOSTED_RUNNER_RESULT_SINK,
    SDK_RESULT_SINK,
    _deduct_alk_sim_cost_once,
    is_reserved_call_metadata_key,
)
from simulate.services.test_executor import (
    claim_voice_call_charge,
    voice_call_usage_event_id,
)
from simulate.views.chat_simulation import (
    _is_platform_owned_execution,
    exclude_platform_owned_calls,
)


@pytest.mark.parametrize(
    "key",
    [
        "simulation_assistant_id",
        "simulation_phone_id",
        "harness_outcome_status",
        "chat_session_id",
        "voice_cost_charged_attempt",
        "harness_custom_flag",
        "harness_run_id",
    ],
)
def test_reserved_call_metadata_keys_reject_backend_and_harness_keys(key):
    """Backend-owned simulation, session, billing, and harness_* keys are reserved."""
    assert is_reserved_call_metadata_key(key) is True


def test_reserved_call_metadata_keys_allow_user_metadata():
    """Ordinary user-supplied call metadata keys remain allowed."""
    assert is_reserved_call_metadata_key("customer_tier") is False
    assert is_reserved_call_metadata_key("region") is False


@pytest.mark.parametrize(
    ("execution_metadata", "source_type", "expected"),
    [
        (
            {"result_sink": HOSTED_RUNNER_RESULT_SINK},
            RunTest.SourceTypes.AGENT_DEFINITION,
            True,
        ),
        ({}, RunTest.SourceTypes.PROMPT, True),
        ({"environment_job_id": "job-1"}, RunTest.SourceTypes.AGENT_DEFINITION, True),
        ({"harness_executions": ["h-1"]}, RunTest.SourceTypes.AGENT_DEFINITION, True),
        ({"result_sink": SDK_RESULT_SINK}, RunTest.SourceTypes.AGENT_DEFINITION, False),
    ],
)
def test_is_platform_owned_execution_covers_hosted_prompt_and_legacy_harness(
    execution_metadata, source_type, expected
):
    """Hosted, prompt-sourced, and legacy harness executions are flagged as platform-owned."""
    execution = SimpleNamespace(
        id="exec-1",
        execution_metadata=execution_metadata,
        run_test=SimpleNamespace(source_type=source_type),
    )
    with (
        patch.object(HostedHarnessJob._base_manager, "filter") as mock_harness_filter,
        patch.object(CreateCallExecution._base_manager, "filter") as mock_create_filter,
    ):
        mock_harness_filter.return_value.exists.return_value = False
        mock_create_filter.return_value.exists.return_value = False
        assert _is_platform_owned_execution(execution) is expected


def test_is_platform_owned_execution_detects_pre_marker_hosted_harness_job():
    """Executions linked to a HostedHarnessJob are platform-owned even without sink markers."""
    execution = SimpleNamespace(
        id="exec-harness-1",
        execution_metadata={},
        run_test=SimpleNamespace(source_type=RunTest.SourceTypes.AGENT_DEFINITION),
    )
    with (
        patch.object(HostedHarnessJob._base_manager, "filter") as mock_harness_filter,
        patch.object(CreateCallExecution._base_manager, "filter") as mock_create_filter,
    ):
        mock_harness_filter.return_value.exists.return_value = True
        mock_create_filter.return_value.exists.return_value = False
        assert _is_platform_owned_execution(execution) is True


def test_exclude_platform_owned_calls_filters_prompt_and_legacy_harness_runs():
    """Plain chat send-message queryset excludes PROMPT and legacy harness executions."""
    qs = MagicMock()
    qs.filter.return_value = qs
    qs.exclude.return_value = qs

    exclude_platform_owned_calls(qs)

    exclude_kwargs = [call.kwargs for call in qs.exclude.call_args_list]
    assert {
        "test_execution__run_test__source_type": RunTest.SourceTypes.PROMPT
    } in exclude_kwargs
    assert {
        "test_execution__execution_metadata__has_key": "environment_job_id"
    } in exclude_kwargs
    assert {
        "test_execution__execution_metadata__has_key": "harness_executions"
    } in exclude_kwargs


def test_alk_text_rerun_billing_uses_attempt_messages_only():
    """ALK text cost deduction bills only the current attempt's messages."""
    call_execution = SimpleNamespace(
        id="call-1",
        simulation_call_type="TEXT",
        duration_seconds=30,
        call_metadata={},
        save=MagicMock(),
    )
    with patch(
        "simulate.services.test_executor.TestExecutor._deduct_call_cost"
    ) as mock_deduct:
        _deduct_alk_sim_cost_once(call_execution)

    mock_deduct.assert_called_once_with(call_execution, attempt_messages_only=True)
    assert call_execution.call_metadata["cost_deducted"] is True


def test_claim_voice_call_charge_is_once_per_attempt_and_allows_rerun():
    """Voice call billing guard blocks retries/re-finalizations and allows a new attempt."""
    t1 = datetime(2026, 12, 15, 1, 0, 0, tzinfo=UTC)
    t2 = t1 + timedelta(minutes=5)
    db_row = SimpleNamespace(id="voice-1", call_metadata={}, save=MagicMock())
    call_exec = SimpleNamespace(id="voice-1", started_at=t1, call_metadata={})

    with (
        patch("simulate.services.test_executor.transaction.atomic") as mock_atomic,
        patch(
            "simulate.services.test_executor.CallExecution.no_workspace_objects"
        ) as mock_mgr,
    ):
        mock_atomic.return_value.__enter__.return_value = None
        mock_atomic.return_value.__exit__.return_value = False
        mock_mgr.select_for_update.return_value.filter.return_value.first.return_value = db_row

        assert claim_voice_call_charge(call_exec) is True
        # Retried or re-finalized same attempt must not charge again
        assert claim_voice_call_charge(call_exec) is False
        # Genuine rerun with new started_at gets a fresh billing slot
        call_exec.started_at = t2
        assert claim_voice_call_charge(call_exec) is True

    first_event_id = voice_call_usage_event_id(
        SimpleNamespace(id="voice-1", started_at=t1)
    )
    second_event_id = voice_call_usage_event_id(
        SimpleNamespace(id="voice-1", started_at=t2)
    )
    assert first_event_id == voice_call_usage_event_id(
        SimpleNamespace(id="voice-1", started_at=t1)
    )
    assert first_event_id != second_event_id
