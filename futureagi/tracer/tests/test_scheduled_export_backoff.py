"""Regression tests for exponential backoff on failed export schedules."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.services.bulk_export import (
    JOB_TIMEOUT_SECONDS,
    fail_export,
    forget_warehouse_credentials,
)
from tracer.services.export_schedule import (
    INTERVALS,
    MAX_RETRY_DELAY,
    RETRY_DELAY,
    SETTLE_DELAY,
    dispatch_due_exports,
)

pytestmark = [pytest.mark.unit, pytest.mark.django_db]

_S3_DESTINATION = {
    "type": "s3",
    "bucket": "export-test",
    "prefix": "archive",
    "region": "us-east-1",
}


def _make_schedule(project, user, *, interval="hourly", destination=None, age_hours=2):
    item = ExportSchedule.objects.create(
        project=project,
        created_by=user,
        row_type="traces",
        format="csv",
        filters={"filters": []},
        interval=interval,
        destination=destination or dict(_S3_DESTINATION),
        encrypted_credentials=b"encrypted-fixture",
        enabled=True,
    )
    backdated = timezone.now() - timedelta(hours=age_hours)
    ExportSchedule.objects.filter(pk=item.pk).update(
        created_at=backdated,
        updated_at=backdated,
    )
    item.refresh_from_db()
    return item


def _make_failed_job(
    schedule,
    *,
    finished_at,
    window_end=None,
    destination=None,
    filters=None,
    error="Export could not be completed. Please retry.",
):
    return BulkExportJob.objects.create(
        project=schedule.project,
        created_by=schedule.created_by,
        schedule=schedule,
        row_type=schedule.row_type,
        format=schedule.format,
        filters=filters or {"filters": []},
        destination=destination or dict(schedule.destination),
        status="failed",
        error=error,
        started_at=finished_at - timedelta(seconds=30),
        finished_at=finished_at,
        window_end=window_end or finished_at,
    )


def _dispatch(now):
    with patch("tracer.tasks.bulk_export.process_bulk_export.delay"):
        return dispatch_due_exports(now=now)


def test_failed_schedule_waits_backoff_before_retry(project, user):
    schedule = _make_schedule(project, user)
    now = timezone.now()
    _make_failed_job(schedule, finished_at=now, window_end=now)

    assert _dispatch(now + RETRY_DELAY - timedelta(minutes=1)) == []

    second_at = now + RETRY_DELAY + timedelta(minutes=1)
    queued = _dispatch(second_at)
    assert len(queued) == 1
    BulkExportJob.objects.filter(pk=queued[0]).update(
        status="failed",
        error="Export could not be completed. Please retry.",
        started_at=second_at,
        finished_at=second_at,
    )

    assert _dispatch(second_at + 2 * RETRY_DELAY - timedelta(minutes=1)) == []
    third = _dispatch(second_at + 2 * RETRY_DELAY + timedelta(minutes=1))
    assert len(third) == 1


def test_backoff_is_capped_at_max_retry_delay(project, user):
    schedule = _make_schedule(project, user, interval="hourly")
    now = timezone.now()
    for idx in range(20):
        finished = now - timedelta(minutes=20 - idx)
        _make_failed_job(schedule, finished_at=finished, window_end=now)
    latest_finished = now
    _make_failed_job(schedule, finished_at=latest_finished, window_end=now)

    assert _dispatch(latest_finished + MAX_RETRY_DELAY - timedelta(minutes=1)) == []
    assert len(_dispatch(latest_finished + MAX_RETRY_DELAY + timedelta(minutes=1))) == 1


def test_backoff_resets_after_success(project, user):
    schedule = _make_schedule(project, user, interval="hourly")
    now = timezone.now()
    _make_failed_job(schedule, finished_at=now, window_end=now)
    _make_failed_job(schedule, finished_at=now, window_end=now)

    # Simulate a completed run advancing the watermark past the failed window.
    ExportSchedule.objects.filter(pk=schedule.pk).update(
        last_run_at=now + timedelta(seconds=1)
    )
    next_due = now + INTERVALS["hourly"] + SETTLE_DELAY + timedelta(seconds=2)
    assert len(_dispatch(next_due)) == 1


def test_backoff_resets_after_schedule_edit(project, user):
    schedule = _make_schedule(project, user, interval="hourly")
    now = timezone.now()
    _make_failed_job(schedule, finished_at=now, window_end=now)
    _make_failed_job(schedule, finished_at=now, window_end=now)

    # Control: without editing the schedule, dispatch is still gated.
    assert _dispatch(now + timedelta(minutes=1)) == []

    # Editing the schedule bumps updated_at past the failure and resets backoff.
    ExportSchedule.objects.filter(pk=schedule.pk).update(
        updated_at=now + timedelta(seconds=30)
    )
    assert len(_dispatch(now + timedelta(minutes=1))) == 1


def test_stale_job_is_failed_then_waits_backoff(project, user):
    schedule = _make_schedule(project, user, interval="hourly")
    now = timezone.now()
    stale_job = BulkExportJob.objects.create(
        project=schedule.project,
        created_by=schedule.created_by,
        schedule=schedule,
        row_type=schedule.row_type,
        format=schedule.format,
        filters={"filters": []},
        destination=dict(_S3_DESTINATION),
        encrypted_credentials=b"secret-creds",
        status="running",
        started_at=now - timedelta(seconds=JOB_TIMEOUT_SECONDS + 400),
        window_end=now,
    )

    # Tick at now marks the stale job failed, clears credentials, and waits.
    assert _dispatch(now) == []
    stale_job.refresh_from_db()
    assert stale_job.status == "failed"
    assert stale_job.finished_at == now
    assert stale_job.encrypted_credentials is None

    assert _dispatch(now + RETRY_DELAY - timedelta(minutes=1)) == []
    assert len(_dispatch(now + RETRY_DELAY + timedelta(minutes=1))) == 1


def test_warehouse_failed_window_retry_is_gated(project, user):
    bq_dest = {
        "type": "bigquery",
        "project_id": "gcp-proj",
        "dataset": "observe_ds",
        "table": "traces_tbl",
    }
    schedule = _make_schedule(project, user, interval="hourly", destination=bq_dest)
    now = timezone.now()
    run_key = str(uuid.uuid4())
    failed = _make_failed_job(
        schedule,
        finished_at=now,
        window_end=now,
        destination={**bq_dest, "run_key": run_key},
        filters={"filters": []},
    )

    assert _dispatch(now + RETRY_DELAY - timedelta(minutes=1)) == []

    queued = _dispatch(now + RETRY_DELAY + timedelta(minutes=1))
    assert len(queued) == 1
    retry_job = BulkExportJob.objects.get(pk=queued[0])
    assert retry_job.window_end == failed.window_end
    assert retry_job.destination["run_key"] == run_key


def test_failed_s3_job_drops_credentials(project, user):
    schedule = _make_schedule(project, user, interval="hourly")
    failed_job = BulkExportJob.objects.create(
        project=project,
        created_by=user,
        schedule=schedule,
        row_type="traces",
        format="csv",
        filters={"filters": []},
        destination=dict(_S3_DESTINATION),
        encrypted_credentials=b"s3-secret-failed",
        status="queued",
    )
    completed_job = BulkExportJob.objects.create(
        project=project,
        created_by=user,
        schedule=schedule,
        row_type="traces",
        format="csv",
        filters={"filters": []},
        destination=dict(_S3_DESTINATION),
        encrypted_credentials=b"s3-secret-completed",
        status="completed",
    )

    fail_export(failed_job.id)
    forget_warehouse_credentials(completed_job.id)

    failed_job.refresh_from_db()
    completed_job.refresh_from_db()
    assert failed_job.encrypted_credentials is None
    assert bytes(completed_job.encrypted_credentials) == b"s3-secret-completed"
