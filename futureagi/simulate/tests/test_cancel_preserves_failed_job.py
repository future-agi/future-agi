"""Unit tests verifying cancel preserves FAILED hosted harness jobs and attempts."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from simulate.services.hosted_harness_gateway import HostedHarnessGateway


def test_mark_attempt_canceled_preserves_failed_attempt_and_failure_details():
    failure = {"code": "sandbox_crashed", "message": "exit code 137"}
    attempt: Any = SimpleNamespace(
        id=uuid.uuid4(),
        terminal_stage="failed",
        terminal_reason="sandbox_crashed",
        terminal_failure=failure,
        save=MagicMock(),
    )

    HostedHarnessGateway._mark_attempt_canceled(
        attempt, "user_canceled", clear_failure=True
    )

    assert attempt.terminal_stage == "failed"
    assert attempt.terminal_reason == "sandbox_crashed"
    assert attempt.terminal_failure == failure
    attempt.save.assert_not_called()


def test_mark_attempt_canceled_preserves_completed_attempt():
    attempt: Any = SimpleNamespace(
        id=uuid.uuid4(),
        terminal_stage="completed",
        terminal_reason="done",
        terminal_failure=None,
        save=MagicMock(),
    )

    HostedHarnessGateway._mark_attempt_canceled(
        attempt, "user_canceled", clear_failure=True
    )

    assert attempt.terminal_stage == "completed"
    attempt.save.assert_not_called()


def test_mark_attempt_canceled_still_cancels_in_progress_attempt():
    attempt: Any = SimpleNamespace(
        id=uuid.uuid4(),
        terminal_stage="",
        terminal_reason="",
        terminal_failure={"code": "old"},
        save=MagicMock(),
    )

    HostedHarnessGateway._mark_attempt_canceled(
        attempt, "user_canceled", clear_failure=True
    )

    assert attempt.terminal_stage == "canceled"
    assert attempt.terminal_reason == "user_canceled"
    assert attempt.terminal_failure is None
    attempt.save.assert_called_once()
