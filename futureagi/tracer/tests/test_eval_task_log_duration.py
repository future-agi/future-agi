"""Regression tests for completed eval task duration timestamps in task logs."""

from datetime import timedelta

import pytest
from django.utils import timezone

from tfc.temporal.eval_tasks import activities
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType


@pytest.mark.django_db
@pytest.mark.parametrize(
    "terminal_status",
    [EvalTaskStatus.COMPLETED, EvalTaskStatus.FAILED],
)
def test_task_logs_backfill_missing_duration_timestamps_for_terminal_historical_task(
    auth_client, eval_task, terminal_status
):
    created = timezone.now() - timedelta(minutes=10)
    updated = created + timedelta(minutes=2)
    EvalTask.objects.filter(id=eval_task.id).update(
        run_type=RunType.HISTORICAL,
        status=terminal_status,
        start_time=None,
        end_time=None,
        created_at=created,
        updated_at=updated,
    )

    response = auth_client.get(
        "/tracer/eval-task/get_eval_task_logs/",
        {"eval_task_id": str(eval_task.id)},
    )

    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["start_time"] is not None
    assert result["end_time"] is not None
    assert result["end_time"] >= result["start_time"]


@pytest.mark.django_db
def test_task_logs_preserve_explicit_timestamps_and_do_not_synthesize_for_running(
    auth_client, eval_task
):
    started = timezone.now() - timedelta(minutes=5)
    EvalTask.objects.filter(id=eval_task.id).update(
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.RUNNING,
        start_time=started,
        end_time=None,
    )

    response = auth_client.get(
        "/tracer/eval-task/get_eval_task_logs/",
        {"eval_task_id": str(eval_task.id)},
    )

    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["start_time"] is not None
    assert result["end_time"] is None


@pytest.mark.django_db
def test_finalize_task_sync_backfills_start_time_and_stamps_end_time(
    monkeypatch, eval_task
):
    EvalTask.objects.filter(id=eval_task.id).update(
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.RUNNING,
        start_time=None,
        end_time=None,
    )
    monkeypatch.setattr(
        "tracer.selectors.eval_tasks.progress.has_undrained_work", lambda _t: False
    )
    monkeypatch.setattr(activities, "_prewarm_instant_summary", lambda _tid: None)
    monkeypatch.setattr(activities, "close_old_connections", lambda: None)

    outcome = activities._finalize_task_sync(str(eval_task.id))

    assert outcome["finalized"] is True
    eval_task.refresh_from_db()
    assert eval_task.status == EvalTaskStatus.COMPLETED
    assert eval_task.start_time == eval_task.created_at
    assert eval_task.end_time is not None
