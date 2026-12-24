"""Unit tests proving late polls for superseded attempts cannot cancel, publish, or settle."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.hosted_sandbox import SandboxNotFoundError


def _make_gateway(client: Any = None) -> HostedHarnessGateway:
    gateway = HostedHarnessGateway.__new__(HostedHarnessGateway)
    gateway.client = client if client is not None else MagicMock()
    gateway._provider_error = None
    return gateway


def _make_attempt(
    *,
    attempt_number: int = 1,
    current_attempt_number: int = 2,
    state: str = HostedHarnessAttempt.State.RUNNING,
    cleanup_verified_at: object = None,
    provider_ref: str = "sbx-old",
) -> tuple[SimpleNamespace, SimpleNamespace]:
    job = SimpleNamespace(
        id=uuid4(),
        state=HostedHarnessJob.State.RUNNING,
        current_attempt_number=current_attempt_number,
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
