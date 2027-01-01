"""Unit tests proving late polls for superseded attempts cannot cancel, publish, or settle."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from simulate.models import CallExecution, HostedHarnessAttempt, HostedHarnessJob
from simulate.services.hosted_harness import request_cancellation, rerun_calls_in_run
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.hosted_sandbox import SandboxNotFoundError, SandboxProviderError
from simulate.tests.test_rerun_calls_in_run import (
    finished_run,  # noqa: F401 -- pytest fixture
    workflow,  # noqa: F401 -- pytest fixture
)


def _make_gateway(client: Any = None) -> HostedHarnessGateway:
    gateway = HostedHarnessGateway.__new__(HostedHarnessGateway)
    gateway.client = client if client is not None else MagicMock()
    gateway._provider_error = None
    return gateway


def _make_attempt(
    *,
    attempt_number: int = 1,
    current_attempt_number: int = 2,
    credentials_revoked_through: int = 0,
    state: str = HostedHarnessAttempt.State.RUNNING,
    cleanup_verified_at: object = None,
    provider_ref: str = "sbx-old",
) -> tuple[SimpleNamespace, SimpleNamespace]:
    job = SimpleNamespace(
        id=uuid4(),
        state=HostedHarnessJob.State.RUNNING,
        current_attempt_number=current_attempt_number,
        credentials_revoked_through=credentials_revoked_through,
        environment_id=None,
        payload={},
        deadline_at=None,
        cancel_requested_at=None,
        deleted=False,
        refresh_from_db=MagicMock(),
    )
    attempt = SimpleNamespace(
        id=uuid4(),
        job_id=job.id,
        job=job,
        attempt_number=attempt_number,
        state=state,
        cleanup_verified_at=cleanup_verified_at,
        provider_ref=provider_ref,
        terminal_event_received=False,
        manifest_acked=False,
        heartbeat_at=None,
        expires_at=None,
        refresh_from_db=MagicMock(),
        save=MagicMock(),
    )
    return job, attempt


@pytest.mark.unit
class TestSupersededAttemptLatePollGuards:
    def test_late_poll_for_displaced_attempt_skips_overdue_cancel_and_inspect(self):
        gateway = _make_gateway()
        job, attempt = _make_attempt(
            attempt_number=1,
            current_attempt_number=2,
            cleanup_verified_at="2026-12-22T00:00:00Z",
        )
        with (
            patch(
                "simulate.services.harness_versioning.validation.overdue",
                return_value=True,
            ),
            patch.object(gateway, "cancel") as mock_cancel,
            patch.object(gateway, "inspect") as mock_inspect,
            patch.object(gateway, "_delete_and_record") as mock_delete,
        ):
            result = gateway._reconcile_completed(attempt, [True])

        assert result is job
        mock_cancel.assert_not_called()
        mock_inspect.assert_not_called()
        mock_delete.assert_not_called()

    def test_late_poll_for_uncleaned_superseded_attempt_deletes_without_retry(self):
        gateway = _make_gateway()
        job, attempt = _make_attempt(
            attempt_number=1,
            current_attempt_number=2,
            cleanup_verified_at=None,
            provider_ref="sbx-old",
        )
        with (
            patch.object(gateway, "cancel") as mock_cancel,
            patch.object(gateway, "inspect") as mock_inspect,
            patch.object(
                gateway, "_delete_and_record", return_value=job
            ) as mock_delete,
        ):
            result = gateway._reconcile_completed(attempt, [True])

        assert result is job
        mock_cancel.assert_not_called()
        mock_inspect.assert_not_called()
        mock_delete.assert_called_once_with(attempt, retry_pending=False)

    def test_attempt_displaced_during_inspect_skips_publish_and_settlement(self):
        gateway = _make_gateway()
        job, attempt = _make_attempt(
            attempt_number=1,
            current_attempt_number=1,
            cleanup_verified_at=None,
            provider_ref="sbx-old",
        )

        def _inspect_and_displace(_attempt):
            job.current_attempt_number = 2
            return {"exit_code": 0, "status": "exited"}

        with (
            patch(
                "simulate.services.harness_versioning.validation.overdue",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_releases.adaptation_settled",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_releases.customization_settled",
                return_value=False,
            ),
            patch(
                "simulate.services.public_benchmark_runtime.e2b_jobs.benchmark_job_settled",
                return_value=False,
            ),
            patch.object(gateway, "inspect", side_effect=_inspect_and_displace),
            patch.object(gateway, "_finish_adaptation") as mock_adapt,
            patch.object(gateway, "_finish_design") as mock_design,
            patch.object(
                gateway, "_delete_and_record", return_value=job
            ) as mock_delete,
        ):
            result = gateway._reconcile_completed(attempt, [True])

        assert result is job
        mock_adapt.assert_not_called()
        mock_design.assert_not_called()
        mock_delete.assert_called_once_with(attempt, retry_pending=False)

    def test_recover_offline_delivery_chunk_skips_superseded_attempt(self):
        gateway = _make_gateway()
        _job, attempt = _make_attempt(
            attempt_number=1,
            current_attempt_number=2,
            state=HostedHarnessAttempt.State.SUPERSEDED,
        )
        with patch.object(gateway, "_recover_offline_delivery") as mock_recover:
            completed, has_more = gateway.recover_offline_delivery_chunk(attempt)

        assert (completed, has_more) == (False, False)
        mock_recover.assert_not_called()

    def test_sandbox_not_found_after_displacement_skips_loss_and_semaphore_release(
        self,
    ):
        client = MagicMock()
        client.name = "e2b"
        gateway = _make_gateway(client)
        job, attempt = _make_attempt(
            attempt_number=1,
            current_attempt_number=1,
            cleanup_verified_at=None,
            provider_ref="sbx-old",
        )

        def _displace_and_raise(_attempt):
            job.current_attempt_number = 2
            raise SandboxNotFoundError("already deleted by newer attempt")

        with (
            patch(
                "simulate.services.harness_versioning.validation.overdue",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_releases.adaptation_settled",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_releases.customization_settled",
                return_value=False,
            ),
            patch(
                "simulate.services.public_benchmark_runtime.e2b_jobs.benchmark_job_settled",
                return_value=False,
            ),
            patch.object(gateway, "inspect", side_effect=_displace_and_raise),
            patch.object(gateway, "_keep_delivered_results") as mock_keep,
            patch(
                "simulate.services.hosted_harness_gateway.forget_attempt_redaction_values"
            ) as mock_forget,
            patch(
                "simulate.services.hosted_harness_gateway.record_cleanup",
                return_value=job,
            ) as mock_record_cleanup,
            patch(
                "simulate.services.hosted_harness_gateway._release_remote_browser_semaphore_best_effort"
            ) as mock_release_sem,
        ):
            result = gateway._reconcile_completed(attempt, [True])

        assert result is job
        mock_keep.assert_not_called()
        mock_forget.assert_called_once_with(attempt.id)
        mock_record_cleanup.assert_called_once()
        assert mock_record_cleanup.call_args.kwargs["retry_pending"] is False
        mock_release_sem.assert_not_called()

    def test_delete_and_record_for_superseded_attempt_keeps_shared_job_resources(self):
        client = MagicMock()
        client.name = "e2b"
        client.get.side_effect = SandboxNotFoundError("gone")
        gateway = _make_gateway(client)
        job, attempt = _make_attempt(
            attempt_number=1,
            current_attempt_number=2,
            state=HostedHarnessAttempt.State.SUPERSEDED,
            cleanup_verified_at=None,
            provider_ref="sbx-old",
        )
        with (
            patch(
                "simulate.services.hosted_harness_gateway.touch_active_slot_heartbeat_by_provider_ref"
            ),
            patch(
                "simulate.services.hosted_harness_gateway.record_cleanup",
                return_value=job,
            ) as mock_record_cleanup,
            patch(
                "simulate.services.hosted_harness_gateway._revoke_sandbox_credentials"
            ) as mock_revoke,
            patch(
                "simulate.services.hosted_harness_gateway._release_remote_browser_semaphore_best_effort"
            ) as mock_release_sem,
            patch(
                "simulate.services.harness_versioning.assembly.release_certify_claim_best_effort"
            ) as mock_release_claim,
            patch.object(gateway, "_cleanup_conversation_runtime") as mock_cleanup_conv,
        ):
            result = gateway._delete_and_record(attempt, retry_pending=False)

        assert result is job
        mock_record_cleanup.assert_called_once()
        mock_revoke.assert_not_called()
        mock_release_sem.assert_not_called()
        mock_release_claim.assert_not_called()
        mock_cleanup_conv.assert_not_called()


def _queued_again_attempt(
    *, revoked: bool = True, **fields: Any
) -> tuple[SimpleNamespace, SimpleNamespace]:
    """The last attempt of a job queued again, which keeps the job's attempt number
    until a replacement registers; with ``revoked=False``, the job's current attempt."""
    return _make_attempt(
        attempt_number=1,
        current_attempt_number=1,
        credentials_revoked_through=1 if revoked else 0,
        **fields,
    )


@contextmanager
def _nothing_settled() -> Iterator[None]:
    """A job with no deadline passed and no outcome recorded: the poll inspects it."""
    releases = "simulate.services.harness_releases"
    benchmarks = "simulate.services.public_benchmark_runtime.e2b_jobs"
    with (
        patch(
            "simulate.services.harness_versioning.validation.overdue",
            return_value=False,
        ),
        patch(f"{releases}.adaptation_settled", return_value=False),
        patch(f"{releases}.customization_settled", return_value=False),
        patch(f"{benchmarks}.benchmark_job_settled", return_value=False),
    ):
        yield


@pytest.mark.unit
class TestRevokedAttemptLatePollGuards:
    """An attempt is displaced as soon as its job is queued again, while no replacement
    has the next attempt number yet."""

    @pytest.mark.parametrize("revoked", [False, True], ids=["current", "revoked"])
    def test_only_the_current_attempt_is_polled(self, revoked):
        gateway = _make_gateway()
        job, attempt = _queued_again_attempt(
            revoked=revoked, cleanup_verified_at="2026-12-22T00:00:00Z"
        )
        with (
            patch(
                "simulate.services.harness_versioning.validation.overdue",
                return_value=True,
            ),
            patch.object(gateway, "cancel", return_value=job) as mock_cancel,
            patch.object(gateway, "inspect") as mock_inspect,
            patch.object(gateway, "_delete_and_record") as mock_delete,
        ):
            result = gateway._reconcile_completed(attempt, [True])

        # The current attempt's check is past its deadline, so its poll stops the job.
        assert mock_cancel.called is not revoked
        assert result is (job if revoked else None)
        mock_inspect.assert_not_called()
        mock_delete.assert_not_called()

    def test_a_revoked_attempt_still_running_is_deleted_without_retry(self):
        gateway = _make_gateway()
        job, attempt = _queued_again_attempt()
        with (
            patch.object(gateway, "cancel") as mock_cancel,
            patch.object(gateway, "inspect") as mock_inspect,
            patch.object(
                gateway, "_delete_and_record", return_value=job
            ) as mock_delete,
        ):
            result = gateway._reconcile_completed(attempt, [True])

        assert result is job
        mock_cancel.assert_not_called()
        mock_inspect.assert_not_called()
        mock_delete.assert_called_once_with(attempt, retry_pending=False)

    @pytest.mark.parametrize(
        "unreachable", [False, True], ids=["exited", "unreachable"]
    )
    def test_an_attempt_revoked_during_inspect_is_only_deleted(self, unreachable):
        gateway = _make_gateway()
        job, attempt = _queued_again_attempt(revoked=False)

        def _inspect_and_revoke(_attempt):
            job.credentials_revoked_through = 1
            if unreachable:
                raise SandboxProviderError("toolbox unavailable", status_code=502)
            return {"exit_code": 0, "status": "exited"}

        with (
            _nothing_settled(),
            patch.object(gateway, "inspect", side_effect=_inspect_and_revoke),
            patch.object(gateway, "_keep_delivered_results") as mock_keep,
            patch.object(gateway, "_finish_adaptation") as mock_adapt,
            patch.object(
                gateway, "_delete_and_record", return_value=job
            ) as mock_delete,
        ):
            result = gateway._reconcile_completed(attempt, [True])

        assert result is job
        mock_keep.assert_not_called()
        mock_adapt.assert_not_called()
        mock_delete.assert_called_once_with(attempt, retry_pending=False)

    def test_a_missing_sandbox_of_a_revoked_attempt_is_no_loss_of_the_job(self):
        gateway = _make_gateway()
        gateway.client.name = "e2b"
        job, attempt = _queued_again_attempt(revoked=False)

        def _revoke_and_raise(_attempt):
            job.credentials_revoked_through = 1
            raise SandboxNotFoundError("already deleted")

        module = "simulate.services.hosted_harness_gateway"
        with (
            _nothing_settled(),
            patch.object(gateway, "inspect", side_effect=_revoke_and_raise),
            patch.object(gateway, "_keep_delivered_results") as mock_keep,
            patch(f"{module}.forget_attempt_redaction_values"),
            patch(f"{module}.record_cleanup", return_value=job) as mock_record,
            patch(
                f"{module}._release_remote_browser_semaphore_best_effort"
            ) as mock_release,
        ):
            result = gateway._reconcile_completed(attempt, [True])

        assert result is job
        mock_keep.assert_not_called()
        mock_record.assert_called_once()
        assert mock_record.call_args.kwargs["retry_pending"] is False
        mock_release.assert_not_called()

    def test_recover_offline_delivery_chunk_skips_a_revoked_attempt(self):
        gateway = _make_gateway()
        _job, attempt = _queued_again_attempt()
        with patch.object(gateway, "_recover_offline_delivery") as mock_recover:
            completed, has_more = gateway.recover_offline_delivery_chunk(attempt)

        assert (completed, has_more) == (False, False)
        mock_recover.assert_not_called()


@pytest.fixture
def queued_rerun(finished_run, workflow):  # noqa: F811 -- imported pytest fixtures
    """A Run whose failed attempt left one call to run again: queued, no replacement
    attempt registered yet. The Run, the queued call and the finished one."""
    HostedHarnessAttempt.no_workspace_objects.filter(job=finished_run).update(
        terminal_stage="failed", state=HostedHarnessAttempt.State.FAILED
    )
    chosen, finished = CallExecution.no_workspace_objects.filter(
        test_execution_id=finished_run.test_execution_id
    ).order_by("call_metadata__harness_scenario_key")
    run = rerun_calls_in_run(finished_run.test_execution, [chosen.id])
    assert run.state == HostedHarnessJob.State.QUEUED
    return run, chosen, finished


@pytest.mark.django_db
class TestQueuedRerunOfAFailedAttempt:
    @staticmethod
    def _statuses(*calls: CallExecution) -> list[str]:
        for call in calls:
            call.refresh_from_db()
        return [call.status for call in calls]

    @staticmethod
    def _gone_gateway() -> HostedHarnessGateway:
        client = MagicMock()
        client.name = "e2b"
        client.get.side_effect = SandboxNotFoundError("gone")
        return _make_gateway(client)

    def test_a_stop_cancels_the_run_and_the_calls_it_left_open(self, queued_rerun):
        run, chosen, finished = queued_rerun

        stopped = self._gone_gateway().cancel(run, reason="user_canceled")

        assert stopped.state == HostedHarnessJob.State.CANCELED
        assert self._statuses(chosen, finished) == [
            CallExecution.CallStatus.CANCELLED,
            CallExecution.CallStatus.COMPLETED,
        ]

    @pytest.mark.parametrize("ending", ["failed", "completed"])
    def test_a_stop_keeps_the_earlier_attempts_own_ending(self, queued_rerun, ending):
        """Its failure says what went wrong then; the Stop is of the rerun after it."""
        run, _chosen, _finished = queued_rerun
        earlier = HostedHarnessAttempt.no_workspace_objects.filter(job=run)
        failure = {"domain": "infrastructure", "code": "sandbox_disappeared"}
        earlier.update(
            terminal_stage=ending,
            state=ending,
            terminal_failure=failure if ending == "failed" else None,
        )
        ended = ("state", "terminal_stage", "terminal_reason", "terminal_failure")
        ending_kept = earlier.values(*ended).get()

        stopped = self._gone_gateway().cancel(run, reason="user_canceled")

        assert stopped.state == HostedHarnessJob.State.CANCELED
        assert stopped.failure is None
        assert earlier.values(*ended).get() == ending_kept

    @pytest.mark.parametrize("stopped", [False, True], ids=["waiting", "stopped"])
    def test_a_late_poll_ends_the_run_only_when_it_was_stopped(
        self, queued_rerun, stopped
    ):
        run, chosen, finished = queued_rerun
        if stopped:
            request_cancellation(run, "user_canceled")

        polled = self._gone_gateway().reconcile_completed(run.attempts.get())

        assert polled is not None
        states, calls = HostedHarnessJob.State, CallExecution.CallStatus
        assert polled.state == (states.CANCELED if stopped else states.QUEUED)
        assert self._statuses(chosen, finished) == [
            calls.CANCELLED if stopped else calls.PENDING,
            calls.COMPLETED,
        ]
