"""Unit tests for structured failure logging in design-review contract reading."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.services.agent_reading_sandbox import ReadOutcome
from simulate.tasks.harness_agent_versions import (
    DESIGN_READING_ATTEMPTS,
    _read_contract,
)

READ_CONTRACT = "simulate.services.agent_reading_sandbox.read_version_contract"
ACTIVITY_INFO = "tfc.logging.temporal.context.try_activity_info"
LOGGER = "simulate.tasks.harness_agent_versions.logger"


def test_retryable_failure_logs_safe_structured_fields_and_raises() -> None:
    outcome = ReadOutcome(
        "failed",
        code="agent_reading_model_error",
        message="sensitive upstream response body with secret=abc",
        retryable=True,
        details={
            "status": 429,
            "error_type": "RateLimitError",
            "reason": "upstream_throttled",
            "authorization": "Bearer super-secret",
            "body": "raw-body-must-not-log",
        },
    )
    info = SimpleNamespace(attempt=1, workflow_run_id="run-1")

    with (
        patch(READ_CONTRACT, return_value=outcome),
        patch(ACTIVITY_INFO, return_value=info),
        patch(LOGGER) as mock_logger,
        pytest.raises(RuntimeError, match="agent_reading_model_error"),
    ):
        _read_contract("ver-1", environment_id="env-1")

    mock_logger.warning.assert_called_once()
    mock_logger.error.assert_not_called()
    event = mock_logger.warning.call_args.args[0]
    kwargs = mock_logger.warning.call_args.kwargs
    assert event == "design_reading_retryable_failure"
    assert kwargs["agent_version_id"] == "ver-1"
    assert kwargs["environment_id"] == "env-1"
    assert kwargs["code"] == "agent_reading_model_error"
    assert kwargs["retryable"] is True
    assert kwargs["attempt"] == 1
    assert kwargs["max_attempts"] == DESIGN_READING_ATTEMPTS
    assert kwargs["status_code"] == 429
    assert kwargs["gateway_failure_kind"] == "provider_busy"
    assert kwargs["error_type"] == "RateLimitError"
    assert kwargs["reason"] == "upstream_throttled"
    assert isinstance(kwargs["duration_ms"], int)
    assert "authorization" not in kwargs
    assert "body" not in kwargs
    assert "message" not in kwargs


def test_terminal_failure_logs_error_with_structured_fields_and_returns_outcome() -> (
    None
):
    outcome = ReadOutcome(
        "failed",
        code="agent_reading_model_error",
        message="model call failed",
        retryable=True,
        details={
            "status": 401,
            "type": "AuthenticationError",
            "reason": "gateway_refused",
        },
    )
    info = SimpleNamespace(attempt=DESIGN_READING_ATTEMPTS, workflow_run_id="run-2")

    with (
        patch(READ_CONTRACT, return_value=outcome),
        patch(ACTIVITY_INFO, return_value=info),
        patch(LOGGER) as mock_logger,
    ):
        result = _read_contract("ver-2", environment_id="env-2")

    assert result is outcome
    mock_logger.warning.assert_not_called()
    mock_logger.error.assert_called_once()
    event = mock_logger.error.call_args.args[0]
    kwargs = mock_logger.error.call_args.kwargs
    assert event == "design_reading_terminal_failure"
    assert kwargs["code"] == "agent_reading_model_error"
    assert kwargs["attempt"] == DESIGN_READING_ATTEMPTS
    assert kwargs["max_attempts"] == DESIGN_READING_ATTEMPTS
    assert kwargs["status_code"] == 401
    assert kwargs["gateway_failure_kind"] == "provider_refused"
    assert kwargs["error_type"] == "AuthenticationError"
    assert kwargs["reason"] == "gateway_refused"
    assert isinstance(kwargs["duration_ms"], int)


def test_non_retryable_failure_on_first_attempt_logs_terminal_error() -> None:
    outcome = ReadOutcome(
        "failed",
        code="agent_reading_invalid",
        message="bad output",
        retryable=False,
        details={"status": True, "reason": "  line1\nline2  "},
    )
    info = SimpleNamespace(attempt=1, workflow_run_id="run-3")

    with (
        patch(READ_CONTRACT, return_value=outcome),
        patch(ACTIVITY_INFO, return_value=info),
        patch(LOGGER) as mock_logger,
    ):
        result = _read_contract("ver-3", environment_id="env-3")

    assert result is outcome
    mock_logger.warning.assert_not_called()
    mock_logger.error.assert_called_once()
    kwargs = mock_logger.error.call_args.kwargs
    assert kwargs["code"] == "agent_reading_invalid"
    assert kwargs["retryable"] is False
    assert "status_code" not in kwargs
    assert kwargs["reason"] == "line1 line2"
