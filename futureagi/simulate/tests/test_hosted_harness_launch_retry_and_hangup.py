"""Regression tests for hosted harness launch submission retry classification on
status-less transport/timeout errors and background retry of failed phone hang-ups
on Stop during RETRY_WAIT."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services.hosted_harness import (
    create_hosted_job,
    record_cleanup,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    _refuses_retry,
)
from simulate.services.hosted_sandbox.base import SandboxProviderError
from simulate.tasks.hosted_harness_cancel import retry_hosted_harness_phone_hangup


def _base_payload(*, agent: dict | None = None) -> dict:
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": agent or {"connector": "http", "config": {}, "secret_refs": {}},
        "scenario_count": 1,
        "seed": 7,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 2,
            "memory_mb": 4096,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": 600,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": ["agent.example.com"],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "retryable_domains": ["infrastructure", "connectivity"],
        },
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1024,
        },
        "metadata": {},
    }


def _phone_payload() -> dict:
    return _base_payload(
        agent={
            "connector": "phone",
            "config": {"phone_number": "+15550001111"},
            "secret_refs": {},
        }
    )


class _DummyClient:
    name = "e2b"


class TestLaunchSubmissionRetryClassification:
    @pytest.mark.parametrize(
        "status_code",
        [None, 408, 429, 500, 502, 503, 504, True, False],
    )
    def test_refuses_retry_keeps_missing_and_transient_statuses_retryable(
        self, status_code
    ):
        assert _refuses_retry(status_code) is False

    @pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422])
    def test_refuses_retry_rejects_non_transient_4xx_statuses(self, status_code):
        assert _refuses_retry(status_code) is True

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "exc",
        [
            pytest.param(
                SandboxProviderError("connection reset by peer", status_code=None),
                id="provider_error_without_status",
            ),
            pytest.param(
                TimeoutError("sandbox create timed out"),
                id="builtin_timeout_error",
            ),
            pytest.param(
                ConnectionError("DNS resolution failed"),
                id="builtin_connection_error",
            ),
        ],
    )
    def test_launch_submission_keeps_statusless_transport_and_timeout_errors_retryable(
        self, organization, exc
    ):
        job, _ = create_hosted_job(
            organization,
            _base_payload(),
            idempotency_key=f"retry-{type(exc).__name__}",
        )
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://api.futureagi.test",
            provider_ref="",
        ).attempt
        gateway = object.__new__(HostedHarnessGateway)
        gateway.client = _DummyClient()

        with (
            patch(
                "simulate.services.sandbox_ephemeral_key.revoke_ephemeral_sandbox_key"
            ),
            patch(
                "simulate.services.hosted_harness_gateway._release_remote_browser_semaphore_best_effort"
            ),
        ):
            failed = gateway._record_launch_failure(attempt, exc)

        failed.refresh_from_db()
        job.refresh_from_db()
        assert failed.state == HostedHarnessAttempt.State.FAILED
        assert job.state == HostedHarnessJob.State.RETRY_WAIT
        assert "provider_status_code" not in (failed.terminal_failure or {}).get(
            "details", {}
        )

    @pytest.mark.django_db
    def test_launch_submission_does_not_retry_400_provider_error(self, organization):
        job, _ = create_hosted_job(
            organization, _base_payload(), idempotency_key="noretry-400"
        )
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://api.futureagi.test",
            provider_ref="",
        ).attempt
        gateway = object.__new__(HostedHarnessGateway)
        gateway.client = _DummyClient()

        with (
            patch(
                "simulate.services.sandbox_ephemeral_key.revoke_ephemeral_sandbox_key"
            ),
            patch(
                "simulate.services.hosted_harness_gateway._release_remote_browser_semaphore_best_effort"
            ),
        ):
            failed = gateway._record_launch_failure(
                attempt, SandboxProviderError("invalid template", status_code=400)
            )

        failed.refresh_from_db()
        job.refresh_from_db()
        assert failed.state == HostedHarnessAttempt.State.FAILED
        assert job.state == HostedHarnessJob.State.FAILED


@pytest.mark.django_db(transaction=True)
class TestRetryWaitPhoneHangupRetry:
    def test_failed_phone_hangup_on_stop_in_retry_wait_schedules_retry_and_confirms(
        self, organization, monkeypatch
    ):
        job, _ = create_hosted_job(
            organization, _phone_payload(), idempotency_key="retry-wait-hangup"
        )
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://api.futureagi.test",
            provider_ref="sbx-retry-wait-1",
        ).attempt
        job = record_cleanup(
            attempt.id,
            provider_ref="sbx-retry-wait-1",
            verified_absent=True,
            retry_pending=True,
            details={"provider": "e2b"},
        )
        assert job.state == HostedHarnessJob.State.RETRY_WAIT

        attempts = {"count": 0}

        def flaky_hangup(_job):
            attempts["count"] += 1
            if attempts["count"] <= 2:
                raise RuntimeError("LiveKit temporarily unavailable")

        scheduled: list[str] = []
        monkeypatch.setattr(
            "simulate.services.phone_telephony.cleanup_hosted_phone_rooms",
            flaky_hangup,
        )
        monkeypatch.setattr(
            "simulate.tasks.hosted_harness_cancel.schedule_phone_hangup_retry",
            lambda job_id: scheduled.append(job_id) or True,
        )

        gateway = object.__new__(HostedHarnessGateway)
        ended = gateway.cancel(job, reason="user_canceled")

        assert ended.state == HostedHarnessJob.State.CANCELED
        job.refresh_from_db()
        assert (
            job.cancel_confirmed_by
            == HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED
        )
        assert scheduled == [str(job.id)]

        # First background retry still fails -> raises so Temporal retries.
        with pytest.raises(RuntimeError, match="LiveKit temporarily unavailable"):
            retry_hosted_harness_phone_hangup(str(job.id))
        job.refresh_from_db()
        assert (
            job.cancel_confirmed_by
            == HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED
        )

        # Second background retry succeeds -> confirms cancellation.
        result = retry_hosted_harness_phone_hangup(str(job.id))
        assert result == {"job_id": str(job.id), "confirmed": True}
        job.refresh_from_db()
        assert (
            job.cancel_confirmed_by
            == HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_ENDED
        )
