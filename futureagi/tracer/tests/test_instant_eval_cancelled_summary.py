"""Tests for cancelled Instant eval summary caching and invalidation."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from tracer.services import instant_eval_answers, instant_eval_run


def _make_run(*, cancelled: bool, answers_version: int = 1):
    return SimpleNamespace(
        pk=uuid.uuid4(),
        eval_task_id=uuid.uuid4(),
        cancelled_at=datetime.now(UTC) if cancelled else None,
        answers_version=answers_version,
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


def _make_view(*, live: bool):
    return SimpleNamespace(
        unit="traces",
        config_ids=["cfg-1"],
        tz=ZoneInfo("UTC"),
        live=live,
    )


def test_keep_summary_uses_short_ttl_while_cancelled_run_has_in_flight():
    task = SimpleNamespace(id=uuid.uuid4(), status="paused")
    run = _make_run(cancelled=True)
    payload = {"status": "cancelled", "answered": 2}

    with patch.object(instant_eval_run.cache, "set") as mock_set:
        instant_eval_run._keep_summary(task, run, _make_view(live=True), payload)
        assert mock_set.call_args.args[2] == 60

        mock_set.reset_mock()
        instant_eval_run._keep_summary(task, run, _make_view(live=False), payload)
        assert mock_set.call_args.args[2] == instant_eval_run.FINISHED_SUMMARY_TTL


def test_sync_before_count_skips_checked_cache_while_entries_in_flight():
    task = SimpleNamespace(id=uuid.uuid4(), status="paused")
    run = _make_run(cancelled=True)

    with (
        patch.object(instant_eval_run, "_has_in_flight", return_value=True),
        patch.object(instant_eval_run.cache, "get", return_value=None),
        patch.object(instant_eval_run.cache, "set") as mock_set,
        patch(
            "tracer.services.instant_eval_answers.ensure_synced",
            return_value=False,
        ) as mock_sync,
    ):
        instant_eval_run._sync_before_count(task, run)
        mock_sync.assert_called_once_with(run, check=False)
        mock_set.assert_not_called()


def test_sync_before_count_checks_cancelled_run_once_in_flight_settles():
    task = SimpleNamespace(id=uuid.uuid4(), status="paused")
    run = _make_run(cancelled=True)

    with (
        patch.object(instant_eval_run, "_has_in_flight", return_value=False),
        patch.object(instant_eval_run.cache, "get", return_value=None),
        patch.object(instant_eval_run.cache, "set") as mock_set,
        patch(
            "tracer.services.instant_eval_answers.ensure_synced",
            return_value=False,
        ) as mock_sync,
    ):
        instant_eval_run._sync_before_count(task, run)
        mock_sync.assert_called_once_with(run, check=True)
        mock_set.assert_called_once()


def test_bump_cancelled_version_increments_only_for_cancelled_runs():
    cancelled_run = _make_run(cancelled=True)
    active_run = _make_run(cancelled=False)
    mock_qs = MagicMock()

    with patch(
        "tracer.models.instant_eval.InstantEvalRun.objects.filter",
        return_value=mock_qs,
    ) as mock_filter:
        instant_eval_answers._bump_cancelled_version(active_run)
        mock_filter.assert_not_called()

        instant_eval_answers._bump_cancelled_version(cancelled_run)
        mock_filter.assert_called_once_with(pk=cancelled_run.pk)
        mock_qs.update.assert_called_once()
