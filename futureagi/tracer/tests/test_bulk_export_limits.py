"""Bulk and scheduled exports at their limits.

A page that stopped at its own time limit resumes from its cursor. A job that
runs out of time, or a bookmark filter the list had to cut, fails with a text
that says what to change. A schedule reads a window that timed out in shorter
parts, and does not repeat another failed attempt on every tick.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.services import bulk_export
from tracer.services.bulk_export import (
    EXPORT_BOOKMARKS_MESSAGE,
    EXPORT_TIMED_OUT_MESSAGE,
    ExportLimitReached,
    ExportPage,
    read_observe_page,
    run_export,
)
from tracer.services.clickhouse.list_cursor import encode_list_cursor
from tracer.services.export_schedule import (
    INTERVALS,
    RETRY_DELAY,
    SETTLE_DELAY,
    SPLIT_FACTOR,
    complete_scheduled_export,
    dispatch_due_exports,
)

pytestmark = pytest.mark.django_db

START = datetime(2026, 11, 1, tzinfo=UTC)
END = datetime(2026, 12, 1, tzinfo=UTC)
OTHER_FAILURE = "Export could not be completed. Please retry."


# --------------------------------------------------------------------------- #
# One page
# --------------------------------------------------------------------------- #


def _cursor(hours):
    """A list cursor whose scan has ``hours`` of the window behind it."""
    return encode_list_cursor(
        resource="observe_traces",
        scope={},
        query={},
        page_size=bulk_export.PAGE_SIZE["traces"],
        window_start=START,
        window_end=END,
        order=("boundary",),
        seen_rows=0,
        scan_slice_end=END - timedelta(hours=hours),
    )


@pytest.fixture
def job(observe_project, user):
    return BulkExportJob.objects.create(
        project=observe_project, created_by=user, row_type="traces", filters={}
    )


@pytest.fixture
def read_page(job, monkeypatch):
    """``read_observe_page`` over a trace list that answers with ``metadata``."""

    def read(metadata, *, cursor=None):
        def list_traces(_view, _request, **_kwargs):
            result = {"metadata": metadata, "table": [], "config": []}
            return SimpleNamespace(status_code=200, data={"result": result})

        monkeypatch.setattr(
            "tracer.views.trace.TraceView.list_traces_of_session", list_traces
        )
        return read_observe_page(job, cursor)

    return read


def _stopped_page(**changes):
    """The metadata of a page that found no row before its time limit."""
    return {
        "total_rows": 0,
        "total_rows_is_lower_bound": True,
        "has_more": True,
        "next_cursor": _cursor(5),
        "query_complete": False,
        "query_exact": False,
        "ordering_exact": False,
        **changes,
    }


def test_a_page_that_stopped_early_is_read_on_from_its_cursor(read_page):
    assert read_page(_stopped_page()).complete is True
    assert read_page(_stopped_page(), cursor=_cursor(2)).complete is True


def test_a_page_whose_cursor_did_not_move_is_incomplete(read_page):
    assert read_page(_stopped_page(), cursor=_cursor(5)).complete is False


@pytest.mark.parametrize(
    "changes",
    [
        {"next_cursor": None},
        {"has_more": False, "next_cursor": None},
        {"query_provenance": "spans_per_session_candidate"},
    ],
)
def test_a_page_that_cannot_resume_exactly_is_incomplete(read_page, changes):
    assert read_page(_stopped_page(**changes)).complete is False


def test_a_cut_bookmark_filter_stops_the_export(read_page):
    metadata = {
        "total_rows": 0,
        "query_complete": True,
        "bookmark_filter_truncated": True,
    }
    with pytest.raises(ExportLimitReached, match="more bookmarked traces"):
        read_page(metadata)
    assert read_page({**metadata, "bookmark_filter_truncated": False}).complete


# --------------------------------------------------------------------------- #
# One job
# --------------------------------------------------------------------------- #


def test_a_job_reads_past_an_empty_page(job):
    pages = [
        ExportPage(rows=[], next_cursor="next", has_more=True),
        ExportPage(rows=[{"trace_id": "t"}]),
    ]
    destination = MagicMock()

    run_export(
        str(job.pk),
        destination=destination,
        read_page=lambda _job, _cursor: pages.pop(0),
    )

    job.refresh_from_db()
    assert (job.status, job.row_count, job.error) == ("completed", 1, "")
    destination.write.assert_called_once()


def test_a_job_out_of_time_says_what_to_change(job, monkeypatch):
    monkeypatch.setattr(bulk_export, "JOB_TIMEOUT_SECONDS", 0)
    destination = MagicMock()

    run_export(str(job.pk), destination=destination, read_page=MagicMock())

    job.refresh_from_db()
    assert (job.status, job.error) == ("failed", EXPORT_TIMED_OUT_MESSAGE)
    destination.write.assert_not_called()


def test_a_job_with_a_cut_bookmark_filter_says_what_to_change(job):
    refused = MagicMock(side_effect=ExportLimitReached(EXPORT_BOOKMARKS_MESSAGE))

    run_export(str(job.pk), destination=MagicMock(), read_page=refused)

    job.refresh_from_db()
    assert (job.status, job.error) == ("failed", EXPORT_BOOKMARKS_MESSAGE)


def test_each_hundred_rows_have_their_own_media_budget(job):
    budgets = []

    def resolve(row, _project, *, budget):
        budgets.append(budget)
        return row

    page = ExportPage(rows=[{"trace_id": str(i)} for i in range(200)])
    with patch.object(bulk_export, "resolve_media", side_effect=resolve):
        run_export(str(job.pk), destination=MagicMock(), read_page=lambda *_args: page)

    assert len({id(budget) for budget in budgets}) == 2
    assert budgets[0] is budgets[99] and budgets[100] is budgets[199]


# --------------------------------------------------------------------------- #
# Schedules
# --------------------------------------------------------------------------- #

BUCKET = {"bucket": "exports", "prefix": "daily", "region": "us-east-1"}
WAREHOUSE = {"type": "bigquery", "project_id": "p", "dataset": "d", "table": "t"}
BACKLOG = timedelta(days=32)


@pytest.fixture
def schedule(observe_project, user):
    """An hourly schedule with 32 days to catch up on."""
    return ExportSchedule.objects.create(
        project=observe_project,
        created_by=user,
        row_type="traces",
        filters={"filters": []},
        interval="hourly",
        destination=BUCKET,
        encrypted_credentials=b"encrypted",
        last_run_at=timezone.now() - BACKLOG,
    )


def _dispatch(now):
    """The one job a tick at ``now`` queued, or None."""
    queued = dispatch_due_exports(now=now)
    assert len(queued) <= 1
    return BulkExportJob.objects.get(pk=queued[0]) if queued else None


def _window(job):
    bounds = job.filters["filters"][-1]["filter_config"]["filter_value"]
    start, end = (parse_datetime(bound) for bound in bounds)
    assert end == job.window_end
    return start, end


def _fail(job, error, at, *, started=True):
    BulkExportJob.objects.filter(pk=job.pk).update(
        status="failed",
        error=error,
        started_at=at - timedelta(minutes=1) if started else None,
        finished_at=at,
    )


def test_a_window_that_timed_out_is_read_in_parts(schedule):
    now = timezone.now()
    lower = schedule.last_run_at
    first = _dispatch(now)
    assert _window(first) == (lower, now - SETTLE_DELAY)

    _fail(first, EXPORT_TIMED_OUT_MESSAGE, now)
    part = (now - SETTLE_DELAY - lower) / SPLIT_FACTOR
    second = _dispatch(now)
    assert _window(second) == (lower, lower + part)

    # A part that is still too long is split again.
    _fail(second, EXPORT_TIMED_OUT_MESSAGE, now)
    third = _dispatch(now)
    assert _window(third)[0] == lower
    assert _window(third)[1] < lower + part / 2

    # A part that finished moves the watermark; the next one follows it.
    BulkExportJob.objects.filter(pk=third.pk).update(status="running")
    complete_scheduled_export(third, location="file", row_count=1)
    fourth = _dispatch(now)
    assert _window(fourth)[0] == third.window_end
    assert _window(fourth)[1] - _window(fourth)[0] == third.window_end - lower


def test_after_the_backlog_a_window_is_whole_again(schedule):
    now = timezone.now()
    first = _dispatch(now)
    _fail(first, EXPORT_TIMED_OUT_MESSAGE, now)
    ExportSchedule.objects.filter(pk=schedule.pk).update(last_run_at=first.window_end)

    later = now + timedelta(hours=3)

    assert _window(_dispatch(later)) == (first.window_end, later - SETTLE_DELAY)


def test_a_failed_attempt_waits_before_it_is_repeated(schedule):
    failed_at = timezone.now()
    _fail(_dispatch(failed_at), OTHER_FAILURE, failed_at)

    assert _dispatch(failed_at + RETRY_DELAY - timedelta(minutes=1)) is None
    assert _dispatch(failed_at + RETRY_DELAY) is not None


def test_every_further_failure_doubles_the_wait(schedule):
    """A wrong bucket key must not read the same rows every 15 minutes."""
    failed_at = timezone.now()
    job = _dispatch(failed_at)
    hour = INTERVALS["hourly"]
    for wait in (RETRY_DELAY, 2 * RETRY_DELAY, hour, 2 * hour):
        _fail(job, OTHER_FAILURE, failed_at)
        assert _dispatch(failed_at + wait - timedelta(minutes=1)) is None
        failed_at += wait
        job = _dispatch(failed_at)
        assert job is not None

    # A window that is exported starts the count again.
    BulkExportJob.objects.filter(pk=job.pk).update(status="running")
    complete_scheduled_export(job, location="file", row_count=1)
    saved_at = failed_at + timedelta(minutes=1)
    ExportSchedule.objects.filter(pk=schedule.pk).update(updated_at=saved_at)
    failed_at = job.window_end + hour + SETTLE_DELAY
    _fail(_dispatch(failed_at), OTHER_FAILURE, failed_at)
    assert _dispatch(failed_at + RETRY_DELAY) is not None


@pytest.mark.parametrize(
    ("interval", "lookback", "longest"),
    [
        pytest.param("hourly", None, timedelta(days=1), id="no-date-range"),
        pytest.param("hourly", timedelta(days=7), timedelta(days=1), id="week"),
        # A longer wait would let rows fall out of the next window.
        pytest.param("hourly", timedelta(days=1), timedelta(hours=12), id="day"),
        pytest.param("hourly", timedelta(minutes=30), timedelta(hours=1), id="short"),
        pytest.param("daily", timedelta(minutes=30), timedelta(days=1), id="daily"),
    ],
)
def test_the_wait_grows_to_a_day_or_half_of_the_lookback(
    schedule, interval, lookback, longest
):
    filters = {"filters": []}
    if lookback is not None:
        filters["relative_window"] = {"lookback_seconds": int(lookback.total_seconds())}
    ExportSchedule.objects.filter(pk=schedule.pk).update(
        interval=interval, filters=filters
    )
    failed_at = timezone.now()
    BulkExportJob.objects.bulk_create(
        BulkExportJob(
            project=schedule.project,
            schedule=schedule,
            row_type="traces",
            status="failed",
            error=OTHER_FAILURE,
            started_at=failed_at,
            finished_at=failed_at,
        )
        for _ in range(12)
    )

    assert _dispatch(failed_at + longest - timedelta(minutes=1)) is None
    assert _dispatch(failed_at + longest) is not None


def test_an_attempt_that_never_ran_is_repeated_at_once(schedule):
    now = timezone.now()
    _fail(_dispatch(now), OTHER_FAILURE, now, started=False)

    assert _dispatch(now + timedelta(minutes=1)) is not None


def test_an_edited_schedule_is_tried_at_once(schedule):
    failed_at = timezone.now()
    _fail(_dispatch(failed_at), OTHER_FAILURE, failed_at)
    edited_at = failed_at + timedelta(seconds=30)
    ExportSchedule.objects.filter(pk=schedule.pk).update(updated_at=edited_at)

    assert _dispatch(failed_at + timedelta(minutes=1)) is not None


def test_a_warehouse_window_that_timed_out_is_split_under_a_new_key(schedule):
    ExportSchedule.objects.filter(pk=schedule.pk).update(destination=WAREHOUSE)
    now = timezone.now()
    first = _dispatch(now)
    _fail(first, EXPORT_TIMED_OUT_MESSAGE, now)

    second = _dispatch(now)

    assert second.window_end < first.window_end
    assert second.destination["run_key"] != first.destination["run_key"]


def test_a_warehouse_window_that_may_have_loaded_rows_is_kept_whole(schedule):
    ExportSchedule.objects.filter(pk=schedule.pk).update(destination=WAREHOUSE)
    now = timezone.now()
    first = _dispatch(now)
    _fail(first, OTHER_FAILURE, now)
    second = _dispatch(now + RETRY_DELAY)
    _fail(second, EXPORT_TIMED_OUT_MESSAGE, now + RETRY_DELAY)

    third = _dispatch(now + RETRY_DELAY)

    assert _window(third) == _window(first)
    assert third.destination["run_key"] == first.destination["run_key"]
