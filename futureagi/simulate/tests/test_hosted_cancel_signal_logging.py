"""Unit tests ensuring hosted cancel signal fallback logs below ERROR."""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.views.run_test import (
    TestExecutionCancelView as _CancelView,
    _is_temporal_workflow_not_found,
)


def _mock_hosted_job():
    return SimpleNamespace(
        id=uuid.uuid4(),
        state="RUNNING",
        cancel_confirmed_by=None,
    )


@pytest.mark.unit
def test_hosted_cancel_signal_not_found_logs_info_without_traceback_and_falls_back(
    caplog,
):
    from temporalio.service import RPCError, RPCStatusCode

    hosted_job = _mock_hosted_job()
    canceled_job = SimpleNamespace(
        id=hosted_job.id,
        state="CLEANING_UP",
        cancel_confirmed_by=None,
    )
    execution = SimpleNamespace(id=uuid.uuid4(), metadata={})
    not_found_exc = RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")

    assert _is_temporal_workflow_not_found(not_found_exc) is True

    qs = MagicMock()
    qs.first.return_value = hosted_job

    with (
        patch(
            "simulate.models.HostedHarnessJob.no_workspace_objects.filter",
            return_value=qs,
        ),
        patch(
            "simulate.services.hosted_harness.request_cancellation",
            return_value=canceled_job,
        ),
        patch(
            "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
            side_effect=not_found_exc,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.HostedHarnessGateway.cancel"
        ) as fallback_cancel,
        caplog.at_level(logging.INFO, logger="simulate.views.run_test"),
    ):
        result = _CancelView()._cancel_with_temporal(execution)

    assert result["success"] is True
    fallback_cancel.assert_called_once_with(hosted_job, reason="user_canceled")
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert error_records == []
    info_records = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO
        and "already ended before cancel signal" in r.getMessage()
    ]
    assert len(info_records) == 1
    assert info_records[0].exc_info is None


@pytest.mark.unit
def test_hosted_cancel_signal_other_error_logs_warning_without_error_and_falls_back(
    caplog,
):
    hosted_job = _mock_hosted_job()
    canceled_job = SimpleNamespace(
        id=hosted_job.id,
        state="CLEANING_UP",
        cancel_confirmed_by=None,
    )
    execution = SimpleNamespace(id=uuid.uuid4(), metadata={})

    qs = MagicMock()
    qs.first.return_value = hosted_job

    with (
        patch(
            "simulate.models.HostedHarnessJob.no_workspace_objects.filter",
            return_value=qs,
        ),
        patch(
            "simulate.services.hosted_harness.request_cancellation",
            return_value=canceled_job,
        ),
        patch(
            "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
            side_effect=RuntimeError("temporal unavailable"),
        ),
        patch(
            "simulate.services.hosted_harness_gateway.HostedHarnessGateway.cancel"
        ) as fallback_cancel,
        caplog.at_level(logging.WARNING, logger="simulate.views.run_test"),
    ):
        result = _CancelView()._cancel_with_temporal(execution)

    assert result["success"] is True
    fallback_cancel.assert_called_once_with(hosted_job, reason="user_canceled")
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert error_records == []
    warning_records = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING
        and "hosted simulation workflow cancellation signal failed" in r.getMessage()
    ]
    assert len(warning_records) == 1
    assert warning_records[0].exc_info is None
