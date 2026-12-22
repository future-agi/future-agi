"""Unit tests for EvalTask last_run and updated_at timestamp consistency."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

import tfc.temporal.eval_tasks.activities as eval_task_activities
import tracer.views.eval_task as eval_task_view
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.services.eval_tasks.reconciler import _stamp_last_run


@pytest.mark.django_db
def test_set_task_status_sync_updates_updated_at(project):
    task = EvalTask.objects.create(
        project=project,
        name="status-ts-task",
        filters={},
        sampling_rate=100.0,
        spans_limit=100,
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.PENDING,
        row_type=RowType.SPANS,
    )
    stale_at = timezone.now() - timedelta(hours=2)
    EvalTask.objects.filter(id=task.id).update(updated_at=stale_at)

    with patch.object(eval_task_activities, "close_old_connections"):
        running_out = eval_task_activities._set_task_status_sync(
            str(task.id),
            EvalTaskStatus.RUNNING,
            expected_status=EvalTaskStatus.PENDING,
        )
    assert running_out["changed"] is True
    task.refresh_from_db()
    assert task.status == EvalTaskStatus.RUNNING
    assert task.updated_at > stale_at

    after_running = task.updated_at
    with patch.object(eval_task_activities, "close_old_connections"):
        done_out = eval_task_activities._set_task_status_sync(
            str(task.id),
            EvalTaskStatus.COMPLETED,
            expected_status=EvalTaskStatus.RUNNING,
        )
    assert done_out["changed"] is True
    task.refresh_from_db()
    assert task.status == EvalTaskStatus.COMPLETED
    assert task.end_time is not None
    assert task.updated_at >= after_running
    assert task.updated_at == task.end_time


@pytest.mark.django_db
def test_stamp_last_run_updates_both_last_run_and_updated_at(project):
    task = EvalTask.objects.create(
        project=project,
        name="stamp-ts-task",
        filters={},
        sampling_rate=100.0,
        spans_limit=100,
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.RUNNING,
        row_type=RowType.SPANS,
    )
    stale_at = timezone.now() - timedelta(hours=3)
    EvalTask.objects.filter(id=task.id).update(last_run=stale_at, updated_at=stale_at)
    task.refresh_from_db()

    stamp = timezone.now()
    _stamp_last_run(task, stamp)

    assert task.last_run == stamp
    assert task.updated_at == stamp
    task.refresh_from_db()
    assert task.last_run == stamp
    assert task.updated_at == stamp


def test_eval_task_create_stamps_utc_last_run_via_timezone_now():
    fixed_utc = datetime(2026, 5, 1, 12, 34, 56, tzinfo=UTC)
    captured: dict[str, object] = {}

    class _NoNaiveNow:
        @staticmethod
        def now(*args, **kwargs):
            raise AssertionError("naive datetime.now() must not be used")

    class _StopAfterCapture(BaseException):
        pass

    view = eval_task_view.EvalTaskViewSet()
    view._scope_project_queryset = lambda qs: qs

    def _capture_serializer(*, data=None, **kwargs):
        captured["last_run"] = data["last_run"]
        raise _StopAfterCapture()

    view.get_serializer = _capture_serializer
    request = MagicMock()
    request.data = {"name": "utc-last-run-task", "filters": {}}

    with (
        patch.object(eval_task_view, "datetime", _NoNaiveNow),
        patch.object(eval_task_view.timezone, "now", return_value=fixed_utc),
        pytest.raises(_StopAfterCapture),
    ):
        inspect.unwrap(eval_task_view.EvalTaskViewSet.create)(view, request)

    assert captured["last_run"] == "2026-05-01T12:34:56.000000Z"
