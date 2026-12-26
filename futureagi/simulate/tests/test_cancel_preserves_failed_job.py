"""Unit tests verifying cancel preserves FAILED hosted harness jobs and attempts."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from simulate.models import HostedHarnessJob
from simulate.services.harness_provider import HostedHarnessProvider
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


@pytest.mark.parametrize(
    "terminal_state",
    [HostedHarnessJob.State.FAILED, HostedHarnessJob.State.COMPLETED],
)
def test_cancel_view_returns_early_for_terminal_job_without_signaling_or_gateway(
    terminal_state,
):
    job_id = uuid.uuid4()
    job: Any = SimpleNamespace(
        id=job_id,
        state=terminal_state,
        cancel_confirmed_by=None,
        refresh_from_db=MagicMock(),
    )
    provider = HostedHarnessProvider.__new__(HostedHarnessProvider)
    request: Any = SimpleNamespace(validated_data={"reason": "user_canceled"})

    with (
        patch.object(HostedHarnessProvider, "_job", return_value=job),
        patch(
            "simulate.services.hosted_harness.request_cancellation",
            return_value=job,
        ) as mock_req_cancel,
        patch(
            "simulate.services.harness_failure_attribution.viewer_audience",
            return_value="customer",
        ),
        patch(
            "simulate.services.harness_provider.serialize_job",
            return_value={"id": str(job_id), "state": terminal_state},
        ),
        patch(
            "simulate.temporal.client.cancel_hosted_harness_gateway_workflow"
        ) as mock_signal,
        patch(
            "simulate.services.hosted_harness_gateway.HostedHarnessGateway"
        ) as mock_gateway,
    ):
        response = provider.cancel(request, str(job_id))

    assert response.status_code == 200
    assert response.data == {"id": str(job_id), "state": terminal_state}
    mock_req_cancel.assert_called_once_with(job, "user_canceled")
    job.refresh_from_db.assert_called_once()
    mock_signal.assert_not_called()
    mock_gateway.assert_not_called()
