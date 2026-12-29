"""Tests for idempotent repeat cancellation while a job is in CLEANING_UP."""

from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.models import HostedHarnessJob
from simulate.services.hosted_harness import (
    DELETE_CANCEL_REASON,
    finish_deferred_delete,
    request_cancellation,
)


def _fake_job(
    *,
    state: str,
    cancel_requested_at: datetime | None = None,
    cancel_reason: str = "",
    cancel_confirmed_at: datetime | None = None,
    cancel_confirmed_by: str = "",
) -> SimpleNamespace:
    return SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        state=state,
        current_stage=state,
        cancel_requested_at=cancel_requested_at,
        cancel_reason=cancel_reason,
        cancel_confirmed_at=cancel_confirmed_at,
        cancel_confirmed_by=cancel_confirmed_by,
        payload={},
        save=MagicMock(),
    )


def _patch_cancel_deps(locked_job: SimpleNamespace, now_ts: datetime):
    qs = MagicMock()
    qs.select_for_update.return_value.get.return_value = locked_job
    return (
        patch(
            "simulate.services.hosted_harness.transaction.atomic",
            side_effect=nullcontext,
        ),
        patch.object(HostedHarnessJob, "no_workspace_objects", qs),
        patch("simulate.services.hosted_harness.timezone.now", return_value=now_ts),
        patch(
            "simulate.services.harness_design_review.close_open_review",
            return_value=False,
        ),
        patch("simulate.services.harness_held_builds.is_held", return_value=False),
    )


def test_repeat_cancel_in_cleaning_up_preserves_cancel_requested_at() -> None:
    original_ts = datetime(2026, 12, 18, 3, 0, 0, tzinfo=UTC)
    later_ts = datetime(2026, 12, 18, 3, 5, 0, tzinfo=UTC)
    job = _fake_job(
        state=HostedHarnessJob.State.CLEANING_UP,
        cancel_requested_at=original_ts,
        cancel_reason="user_canceled",
    )

    p1, p2, p3, p4, p5 = _patch_cancel_deps(job, later_ts)
    with p1, p2, p3, p4, p5:
        result = request_cancellation(job, "user_canceled")

    assert result is job
    assert job.cancel_requested_at == original_ts
    assert job.state == HostedHarnessJob.State.CLEANING_UP
    job.save.assert_not_called()


def test_repeat_cancel_after_cleanup_failed_preserves_confirmation() -> None:
    original_ts = datetime(2026, 12, 18, 3, 0, 0, tzinfo=UTC)
    failed_ts = datetime(2026, 12, 18, 3, 2, 0, tzinfo=UTC)
    later_ts = datetime(2026, 12, 18, 3, 5, 0, tzinfo=UTC)
    job = _fake_job(
        state=HostedHarnessJob.State.CLEANING_UP,
        cancel_requested_at=original_ts,
        cancel_reason="user_canceled",
        cancel_confirmed_at=failed_ts,
        cancel_confirmed_by=HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED,
    )

    p1, p2, p3, p4, p5 = _patch_cancel_deps(job, later_ts)
    with p1, p2, p3, p4, p5:
        result = request_cancellation(job, "user_canceled")

    assert result is job
    assert job.cancel_requested_at == original_ts
    assert job.cancel_confirmed_at == failed_ts
    assert job.cancel_confirmed_by == HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED
    job.save.assert_not_called()


def test_terminal_job_returns_early_unchanged() -> None:
    later_ts = datetime(2026, 12, 18, 3, 5, 0, tzinfo=UTC)
    for state in (
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    ):
        job = _fake_job(state=state)
        p1, p2, p3, p4, p5 = _patch_cancel_deps(job, later_ts)
        with p1, p2, p3, p4, p5:
            result = request_cancellation(job, "user_canceled")
        assert result is job
        assert job.state == state
        job.save.assert_not_called()


def test_first_cancel_of_running_job_stamps_and_transitions_to_cleaning_up() -> None:
    now_ts = datetime(2026, 12, 18, 3, 5, 0, tzinfo=UTC)
    job = _fake_job(state=HostedHarnessJob.State.RUNNING)

    p1, p2, p3, p4, p5 = _patch_cancel_deps(job, now_ts)
    with p1, p2, p3, p4, p5:
        result = request_cancellation(job, "user_canceled")

    assert result is job
    assert job.state == HostedHarnessJob.State.CLEANING_UP
    assert job.current_stage == HostedHarnessJob.State.CLEANING_UP
    assert job.cancel_requested_at == now_ts
    assert job.cancel_reason == "user_canceled"
    assert job.cancel_confirmed_at is None
    assert job.cancel_confirmed_by == ""
    job.save.assert_called_once()


def test_delete_while_cleaning_up_upgrades_cancel_reason_and_preserves_stop_metadata() -> (
    None
):
    original_ts = datetime(2026, 12, 18, 3, 0, 0, tzinfo=UTC)
    failed_ts = datetime(2026, 12, 18, 3, 2, 0, tzinfo=UTC)
    later_ts = datetime(2026, 12, 18, 3, 5, 0, tzinfo=UTC)
    job = _fake_job(
        state=HostedHarnessJob.State.CLEANING_UP,
        cancel_requested_at=original_ts,
        cancel_reason="user_canceled",
        cancel_confirmed_at=failed_ts,
        cancel_confirmed_by=HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED,
    )
    job.deleted = False
    job.deleted_at = None
    job.environment_id = None
    job.run_test_id = None

    p1, p2, p3, p4, p5 = _patch_cancel_deps(job, later_ts)
    with p1, p2, p3, p4, p5:
        result = request_cancellation(job, DELETE_CANCEL_REASON)

    assert result is job
    assert job.cancel_reason == DELETE_CANCEL_REASON
    assert job.cancel_requested_at == original_ts
    assert job.cancel_confirmed_at == failed_ts
    assert job.cancel_confirmed_by == HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED
    job.save.assert_called_once_with(update_fields=["cancel_reason", "updated_at"])

    # Once cleanup finishes, deferred delete sees the upgraded cancel_reason and hides the job.
    with (
        patch(
            "simulate.services.harness_build_checkpoint.clear_build_checkpoint_on_commit",
            return_value=[],
        ),
        patch("simulate.services.hosted_harness._hide_run_test") as hide_run_test,
        patch("simulate.services.hosted_harness.timezone.now", return_value=later_ts),
    ):
        fields = finish_deferred_delete(job)

    assert fields == ["deleted", "deleted_at"]
    assert job.deleted is True
    assert job.deleted_at == later_ts
    hide_run_test.assert_called_once_with(job)


def test_repeat_delete_or_non_delete_cancel_in_cleaning_up_preserves_delete_reason() -> (
    None
):
    original_ts = datetime(2026, 12, 18, 3, 0, 0, tzinfo=UTC)
    later_ts = datetime(2026, 12, 18, 3, 5, 0, tzinfo=UTC)
    for reason in (DELETE_CANCEL_REASON, "user_canceled", "fix_ended"):
        job = _fake_job(
            state=HostedHarnessJob.State.CLEANING_UP,
            cancel_requested_at=original_ts,
            cancel_reason=DELETE_CANCEL_REASON,
        )
        p1, p2, p3, p4, p5 = _patch_cancel_deps(job, later_ts)
        with p1, p2, p3, p4, p5:
            result = request_cancellation(job, reason)

        assert result is job
        assert job.cancel_reason == DELETE_CANCEL_REASON
        assert job.cancel_requested_at == original_ts
        job.save.assert_not_called()
