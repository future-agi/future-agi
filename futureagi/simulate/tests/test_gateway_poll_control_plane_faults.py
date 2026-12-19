"""Unit tests for preserving healthy sandboxes on provider 429/5xx poll faults."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from django.utils import timezone

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services import hosted_harness_gateway as gateway_mod
from simulate.services.hosted_sandbox.base import (
    SandboxCapacityError,
    SandboxProviderError,
    SandboxProviderRetryableError,
)


def _make_stale_attempt_and_gateway(inspect_error: Exception):
    stale_at = timezone.now() - timedelta(minutes=15)
    job = SimpleNamespace(
        id=uuid.uuid4(),
        state=HostedHarnessJob.State.RUNNING,
        payload={},
        refresh_from_db=MagicMock(),
    )
    attempt = SimpleNamespace(
        id=uuid.uuid4(),
        job=job,
        attempt_number=1,
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref="sbx-healthy-1",
        cleanup_verified_at=None,
        heartbeat_at=stale_at,
        created_at=stale_at,
        terminal_event_received=False,
        refresh_from_db=MagicMock(),
    )
    gw: Any = gateway_mod.HostedHarnessGateway.__new__(gateway_mod.HostedHarnessGateway)
    gw.client = SimpleNamespace(name="e2b")
    gw.inspect = MagicMock(side_effect=inspect_error)
    gw._end_seed_wait_unseen = MagicMock()
    gw._keep_delivered_results = MagicMock(return_value=False)
    gw._delete_and_record = MagicMock(return_value=job)
    return gw, attempt


def test_control_plane_throttle_and_5xx_classifier():
    fn = gateway_mod._is_provider_control_plane_throttle_or_5xx

    assert fn(SandboxProviderError("rate limited", status_code=429)) is True
    assert fn(SandboxProviderError("bad gateway", status_code=502)) is True
    assert fn(SandboxProviderError("unavailable", status_code=503)) is True
    assert fn(SandboxCapacityError("quota hit")) is True
    assert fn(SandboxProviderRetryableError("retryable", status_code=504)) is True

    assert fn(SandboxProviderError("bad request", status_code=400)) is False
    assert fn(SandboxProviderError("not found", status_code=404)) is False
    assert fn(SandboxProviderError("toolbox unreachable", status_code=None)) is False


def test_reconcile_keeps_healthy_sandbox_on_429_or_5xx_past_grace():
    for exc in (
        SandboxProviderError("rate limited", status_code=429),
        SandboxProviderError("service unavailable", status_code=503),
        SandboxCapacityError("provider throttled"),
    ):
        gw, attempt = _make_stale_attempt_and_gateway(exc)
        with patch(
            "simulate.services.harness_versioning.validation.overdue",
            return_value=False,
        ):
            result = gw._reconcile_completed(attempt, [True])

        assert result is None
        gw._keep_delivered_results.assert_not_called()
        gw._delete_and_record.assert_not_called()


def test_reconcile_replaces_sandbox_on_non_throttle_error_past_grace():
    gw, attempt = _make_stale_attempt_and_gateway(
        SandboxProviderError("toolbox unreachable", status_code=None)
    )
    with patch(
        "simulate.services.harness_versioning.validation.overdue",
        return_value=False,
    ):
        result = gw._reconcile_completed(attempt, [True])

    assert result is attempt.job
    gw._keep_delivered_results.assert_called_once()
    gw._delete_and_record.assert_called_once()
