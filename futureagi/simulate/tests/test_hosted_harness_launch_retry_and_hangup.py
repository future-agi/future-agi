"""Regression tests for hosted harness launch submission retry classification on
status-less transport/timeout errors and background retry of failed phone hang-ups
on Stop during RETRY_WAIT."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from simulate.constants.hosted_harness import DELETE_CANCEL_REASON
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

    def test_failed_phone_hangup_on_a_deleted_environment_is_retried_and_confirmed(
        self, organization, monkeypatch
    ):
        job, _ = create_hosted_job(
            organization, _phone_payload(), idempotency_key="deleted-hangup"
        )
        hang_ups: list[str] = []

        def flaky_hangup(hung_up):
            hang_ups.append(str(hung_up.id))
            if len(hang_ups) == 1:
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

        object.__new__(HostedHarnessGateway).cancel(job, reason=DELETE_CANCEL_REASON)

        ended = HostedHarnessJob._base_manager.get(id=job.id)
        assert ended.deleted is True
        assert (
            ended.cancel_confirmed_by
            == HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED
        )
        assert scheduled == [str(job.id)]

        retry_hosted_harness_phone_hangup(str(job.id))

        assert hang_ups == [str(job.id), str(job.id)]
        ended.refresh_from_db()
        assert (
            ended.cancel_confirmed_by
            == HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_ENDED
        )


class TestLaunchSubmissionErrorClasses:
    """Pin launch submission error classification and retry decisions for 408/409/429,
    claim-moved-on aborts, and Daytona SDK exception wrapping."""

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("exc", "expected_job_state", "expected_status"),
        [
            pytest.param(
                SandboxProviderError("request timed out", status_code=408),
                HostedHarnessJob.State.RETRY_WAIT,
                408,
                id="http_408_retryable",
            ),
            pytest.param(
                SandboxProviderError("sandbox conflict", status_code=409),
                HostedHarnessJob.State.FAILED,
                409,
                id="http_409_non_retryable",
            ),
            pytest.param(
                SandboxProviderError("rate limited", status_code=429),
                HostedHarnessJob.State.RETRY_WAIT,
                429,
                id="http_429_retryable",
            ),
        ],
    )
    def test_launch_submission_408_409_429_retry_classification(
        self, organization, exc, expected_job_state, expected_status
    ):
        from simulate.services.hosted_sandbox.base import (
            SandboxCapacityError,
            SandboxConflictError,
        )

        typed_exc: Exception = exc
        if expected_status == 409:
            typed_exc = SandboxConflictError(str(exc), status_code=409)
        elif expected_status == 429:
            typed_exc = SandboxCapacityError(str(exc), status_code=429)

        job, _ = create_hosted_job(
            organization,
            _base_payload(),
            idempotency_key=f"launch-err-{expected_status}",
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
            failed = gateway._record_launch_failure(attempt, typed_exc)

        failed.refresh_from_db()
        job.refresh_from_db()
        assert failed.state == HostedHarnessAttempt.State.FAILED
        assert job.state == expected_job_state
        assert (failed.terminal_failure or {}).get("details", {}).get(
            "provider_status_code"
        ) == expected_status

    @pytest.mark.django_db
    @pytest.mark.parametrize("supports_deferral", [True, False])
    def test_launch_claim_moved_on_aborts_without_creating_sandbox(
        self, organization, supports_deferral
    ):
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_gateway import SandboxCapacityDeferred

        job, _ = create_hosted_job(
            organization,
            _base_payload(),
            idempotency_key=f"claim-moved-{supports_deferral}",
        )
        gateway = object.__new__(HostedHarnessGateway)
        create_called = []

        class _NeverCreateClient:
            name = "daytona"
            create_timeout_seconds = 60

            def create(self, *args, **kwargs):
                create_called.append((args, kwargs))
                raise AssertionError(
                    "client.create must not be called after lease loss"
                )

        gateway.client = _NeverCreateClient()

        expected_exc = (
            SandboxCapacityDeferred if supports_deferral else HostedHarnessError
        )
        with (
            patch(
                "simulate.services.hosted_harness_gateway.refresh_acquiring_lease",
                return_value=False,
            ),
            pytest.raises(expected_exc) as exc_info,
        ):
            gateway.launch(
                job,
                endpoint_base_url="https://api.futureagi.test",
                slot_id="slot-moved-on",
                supports_capacity_deferral=supports_deferral,
            )

        assert create_called == []
        assert (
            HostedHarnessAttempt.no_workspace_objects.filter(job_id=job.id).count() == 0
        )
        if not supports_deferral:
            assert exc_info.value.code == "sandbox_acquiring_lease_lost"
            assert exc_info.value.retryable is True

    def test_daytona_not_sent_wrap_preserves_error_classes_and_retry_decisions(
        self, monkeypatch
    ):
        import sys
        import types

        from simulate.services.hosted_sandbox import daytona as daytona_mod
        from simulate.services.hosted_sandbox.base import (
            SandboxCapacityError,
            SandboxConflictError,
            SandboxNotFoundError,
        )

        class _FakeDaytonaError(Exception):
            def __init__(self, message, status_code=None, headers=None):
                super().__init__(message)
                self.status_code = status_code
                self.headers = headers

        class _FakeDaytonaNotFoundError(_FakeDaytonaError):
            pass

        class _FakeDaytonaConflictError(_FakeDaytonaError):
            pass

        class _FakeDaytonaRateLimitError(_FakeDaytonaError):
            pass

        fake_sdk = types.SimpleNamespace(
            DaytonaError=_FakeDaytonaError,
            DaytonaNotFoundError=_FakeDaytonaNotFoundError,
            DaytonaConflictError=_FakeDaytonaConflictError,
            DaytonaRateLimitError=_FakeDaytonaRateLimitError,
        )
        monkeypatch.setitem(sys.modules, "daytona", fake_sdk)

        def _raise(exc):
            raise exc

        with pytest.raises(SandboxCapacityError) as rate_exc:
            daytona_mod._call(
                _raise,
                _FakeDaytonaRateLimitError(
                    "too many requests", status_code=429, headers={"Retry-After": "12"}
                ),
            )
        assert rate_exc.value.status_code == 429
        assert rate_exc.value.retry_after_seconds == 12.0
        assert _refuses_retry(rate_exc.value.status_code) is False

        with pytest.raises(SandboxConflictError) as conflict_exc:
            daytona_mod._call(
                _raise, _FakeDaytonaConflictError("already exists", status_code=409)
            )
        assert conflict_exc.value.status_code == 409
        assert _refuses_retry(conflict_exc.value.status_code) is True

        with pytest.raises(SandboxNotFoundError) as not_found_exc:
            daytona_mod._call(
                _raise, _FakeDaytonaNotFoundError("missing snapshot", status_code=404)
            )
        assert not_found_exc.value.status_code == 404
        assert _refuses_retry(not_found_exc.value.status_code) is True

        with pytest.raises(SandboxProviderError) as timeout_exc:
            daytona_mod._call(
                _raise, _FakeDaytonaError("gateway timeout", status_code=408)
            )
        assert timeout_exc.value.status_code == 408
        assert _refuses_retry(timeout_exc.value.status_code) is False

        with pytest.raises(SandboxProviderError) as transport_exc:
            daytona_mod._call(
                _raise, _FakeDaytonaError("connection not sent", status_code=None)
            )
        assert transport_exc.value.status_code is None
        assert _refuses_retry(transport_exc.value.status_code) is False

        with pytest.raises(RuntimeError, match="unwrapped"):
            daytona_mod._call(_raise, RuntimeError("unwrapped"))

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("retryable", "expected_job_state"),
        [
            (False, HostedHarnessJob.State.FAILED),
            (True, HostedHarnessJob.State.RETRY_WAIT),
        ],
    )
    def test_launch_submission_not_sent_hosted_error_respects_retryable(
        self, organization, retryable, expected_job_state
    ):
        from simulate.services.hosted_harness import HostedHarnessError

        job, _ = create_hosted_job(
            organization,
            _base_payload(),
            idempotency_key=f"not-sent-wrap-{retryable}",
        )
        attempt = register_attempt(
            job.id,
            endpoint_base_url="https://api.futureagi.test",
            provider_ref="",
        ).attempt
        gateway = object.__new__(HostedHarnessGateway)
        gateway.client = _DummyClient()

        err = HostedHarnessError(
            "build_request_not_sent",
            "launch request could not be sent",
            status_code=503 if retryable else 400,
            retryable=retryable,
        )
        with (
            patch(
                "simulate.services.sandbox_ephemeral_key.revoke_ephemeral_sandbox_key"
            ),
            patch(
                "simulate.services.hosted_harness_gateway._release_remote_browser_semaphore_best_effort"
            ),
        ):
            failed = gateway._record_launch_failure(attempt, err)

        failed.refresh_from_db()
        job.refresh_from_db()
        assert failed.state == HostedHarnessAttempt.State.FAILED
        assert job.state == expected_job_state
        assert (failed.terminal_failure or {}).get("domain") == "environment"
        assert (failed.terminal_failure or {}).get("code") == "build_request_not_sent"
