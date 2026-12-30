"""Serialize due-window claims; only a successful upload advances the watermark."""

import uuid
from copy import deepcopy
from datetime import timedelta
from functools import partial

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.serializers.bulk_export import validate_export_query
from tracer.services.bulk_export import (
    EXPORT_TIMED_OUT_MESSAGE,
    JOB_TIMEOUT_SECONDS,
    fail_export,
    forget_warehouse_credentials,
)
from tracer.services.export_destination import WAREHOUSE_TYPES

INTERVALS = {"hourly": timedelta(hours=1), "daily": timedelta(days=1)}

# An attempt that ran and failed waits this long before its first retry,
# doubling on each consecutive failure up to the schedule's own interval.
RETRY_DELAY = timedelta(minutes=15)
RETRY_BACKOFF_MAX_EXPONENT = 16
# A window that timed out is read in parts this many times shorter.
SPLIT_FACTOR = 4
MIN_PART = timedelta(minutes=1)

# A schedule saved from an Observe view keeps the view's date range as a
# lookback, resolved against each run's time, never as fixed dates.
RELATIVE_WINDOW = "relative_window"
MAX_LOOKBACK_SECONDS = 366 * 24 * 3600


def _absolute_date_range_seconds(item):
    """Lookback of a top-level view date range, capped at MAX_LOOKBACK_SECONDS.

    Returns None for any other filter.
    """
    if not isinstance(item, dict) or item.get("column_id") != "created_at":
        return None
    config = item.get("filter_config")
    if (
        not isinstance(config, dict)
        or config.get("col_type") not in (None, "", "SYSTEM_METRIC")
        or config.get("filter_type") != "datetime"
        or config.get("filter_op") != "between"
    ):
        return None
    value = config.get("filter_value")
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(isinstance(bound, str) for bound in value)
    ):
        return None
    try:
        start, end = (parse_datetime(bound) for bound in value)
    except ValueError:
        return None
    if start is None or end is None or (start.tzinfo is None) != (end.tzinfo is None):
        return None
    seconds = int((end - start).total_seconds())
    return min(seconds, MAX_LOOKBACK_SECONDS) if seconds > 0 else None


def relativize_schedule_filters(options):
    """Replace the view's absolute date range with its lookback for storage."""
    if not isinstance(options, dict) or not isinstance(options.get("filters"), list):
        return options
    kept, lookbacks = [], []
    for item in options["filters"]:
        seconds = _absolute_date_range_seconds(item)
        if seconds is None:
            kept.append(item)
        else:
            lookbacks.append(seconds)
    if not lookbacks:
        return options
    window = options.get(RELATIVE_WINDOW)
    if isinstance(window, dict) and type(window.get("lookback_seconds")) is int:
        lookbacks.append(window["lookback_seconds"])
    # Several ranges intersect: the narrowest lookback bounds every run.
    return {
        **options,
        "filters": kept,
        RELATIVE_WINDOW: {"lookback_seconds": min(lookbacks)},
    }


def split_relative_window(options):
    """Return (query options for validate_export_query, lookback or None).

    Raises ValueError for a malformed window; legacy schedules have none.
    """
    if not isinstance(options, dict) or RELATIVE_WINDOW not in options:
        return options, None
    query = {key: value for key, value in options.items() if key != RELATIVE_WINDOW}
    window = options[RELATIVE_WINDOW]
    seconds = window.get("lookback_seconds") if isinstance(window, dict) else None
    if (
        not isinstance(window, dict)
        or set(window) != {"lookback_seconds"}
        or type(seconds) is not int
        or not 0 < seconds <= MAX_LOOKBACK_SECONDS
    ):
        raise ValueError(
            f'relative_window must be {{"lookback_seconds": 1..{MAX_LOOKBACK_SECONDS}}}.'
        )
    return query, timedelta(seconds=seconds)


def window_start(*, watermark, now, interval, lookback):
    """Lower bound of a run: the watermark, bounded by run time minus lookback.

    The lookback is never narrower than two intervals, so a view showing
    the last few minutes, ordinary tick lateness or one missed run never
    silently drops rows between consecutive runs.
    """
    if lookback is None:
        return watermark
    return max(watermark, now - max(lookback, 2 * INTERVALS[interval]))


def last_run_status(schedule_id) -> str | None:
    """The status of the schedule's newest run, or None before its first run."""
    return (
        BulkExportJob.objects.filter(schedule_id=schedule_id)
        .order_by("-created_at")
        .values_list("status", flat=True)
        .first()
    )


def last_run_statuses(schedule_ids) -> dict:
    """The newest run's status per schedule, in one query."""
    rows = (
        BulkExportJob.objects.filter(schedule_id__in=schedule_ids)
        .order_by("schedule_id", "-created_at")
        .distinct("schedule_id")
        .values_list("schedule_id", "status")
    )
    return dict(rows)


def _enqueue(job_id):
    from tracer.tasks.bulk_export import process_bulk_export

    try:
        process_bulk_export.delay(job_id)
    except Exception:  # noqa: BLE001 - broker enqueue boundary; mark job failed for next schedule retry
        fail_export(
            job_id,
            "Export could not be queued. It will be retried on the next schedule tick.",
        )


def _target_identity(destination):
    """What a destination writes to: a different identity is a different table
    or bucket, which holds none of an earlier attempt's rows."""
    destination = destination or {}
    keys = {
        "bigquery": ("project_id", "dataset", "table"),
        "snowflake": ("account", "database", "schema", "table"),
    }.get(destination.get("type"), ("bucket", "prefix"))
    return (destination.get("type"), *(destination.get(key) for key in keys))


def _attempts_spent(schedule, retry):
    """Failed BigQuery attempts of one run key: its job ids are used up."""
    from tracer.services.export_destination import BIGQUERY_RESUBMITS

    if (retry.destination or {}).get("type") != "bigquery":
        return False
    return (
        BulkExportJob.objects.filter(
            schedule=schedule,
            status="failed",
            destination__run_key=retry.destination["run_key"],
        ).count()
        >= BIGQUERY_RESUBMITS
    )


def _loaded_nothing(schedule, job):
    """Whether no attempt of ``job``'s run key got as far as its destination.

    A window times out while its rows are still being read. Any other failure
    of the key can have come after rows landed, so its window is kept whole.
    """
    if job.error != EXPORT_TIMED_OUT_MESSAGE:
        return False
    return not BulkExportJob.objects.filter(
        ~Q(error=EXPORT_TIMED_OUT_MESSAGE),
        schedule=schedule,
        destination__run_key=job.destination["run_key"],
    ).exists()


def _failed_window(schedule, lower):
    """The schedule's latest window if it failed and was never completed.

    Only warehouse windows are re-run exactly: their destination dedupes by
    run key. A completed window moved the watermark to its end, so it never
    matches ``window_end > lower``. A window that timed out before it loaded
    anything is not re-run either: the next one is a part of it.
    """
    latest = (
        BulkExportJob.objects.filter(schedule=schedule, window_end__gt=lower)
        .order_by("-created_at")
        .first()
    )
    if (
        latest is not None
        and latest.status == "failed"
        and (latest.destination or {}).get("type") in WAREHOUSE_TYPES
        and (latest.destination or {}).get("run_key")
        and not _loaded_nothing(schedule, latest)
    ):
        return latest
    return None


def _retry_not_before(schedule, lower):
    """Earliest time a failed schedule may retry, or None when not gated.

    A failed run waits ``RETRY_DELAY``, doubling on each consecutive failure
    up to ``INTERVALS[schedule.interval]``. Timed-out windows (which split
    immediately), jobs that never started, failures before the last success
    (``window_end <= lower``), and failures before the last schedule edit do
    not delay the next attempt.
    """
    latest = (
        BulkExportJob.objects.filter(schedule=schedule, window_end__gt=lower)
        .order_by("-created_at")
        .first()
    )
    if (
        latest is None
        or latest.status != "failed"
        or latest.error == EXPORT_TIMED_OUT_MESSAGE
        or latest.started_at is None
    ):
        return None
    last_finished = latest.finished_at or latest.created_at
    if schedule.updated_at > last_finished:
        return None
    failed = (
        BulkExportJob.objects.filter(
            Q(finished_at__gte=schedule.updated_at)
            | Q(finished_at__isnull=True, created_at__gte=schedule.updated_at),
            schedule=schedule,
            status="failed",
            window_end__gt=lower,
            started_at__isnull=False,
        )
        .exclude(error=EXPORT_TIMED_OUT_MESSAGE)
        .order_by("-created_at")
    )
    # Bounded: the exponent is capped, so never count more rows than that.
    attempts = len(
        failed.values_list("pk", flat=True)[: RETRY_BACKOFF_MAX_EXPONENT + 1]
    )
    if attempts == 0:
        return None
    delay = min(
        RETRY_DELAY * 2 ** min(attempts - 1, RETRY_BACKOFF_MAX_EXPONENT),
        INTERVALS[schedule.interval],
    )
    return last_finished + delay


def _part_length(schedule, lower):
    """How much of the backlog one run may read, or None for all of it.

    Set until the watermark has passed every window that timed out: a
    fraction of the last one that did, so a part that is still too long is
    split again.
    """
    timed_out = BulkExportJob.objects.filter(
        schedule=schedule, status="failed", error=EXPORT_TIMED_OUT_MESSAGE
    )
    if not timed_out.filter(window_end__gt=lower).exists():
        return None
    latest = timed_out.latest("created_at")
    # ``_new_window`` adds the window's own range last.
    window = latest.filters["filters"][-1]["filter_config"]["filter_value"]
    start, end = (parse_datetime(bound) for bound in window)
    assert start is not None and end is not None
    return max((end - start) / SPLIT_FACTOR, MIN_PART)


def _new_window(schedule, lower, now):
    # Legacy schedules (no relative window) keep any saved absolute
    # range as an ordinary predicate, exactly as before.
    options, lookback = split_relative_window(deepcopy(schedule.filters))
    validated = validate_export_query(schedule.row_type, options, schedule.project_id)
    start = window_start(
        watermark=lower, now=now, interval=schedule.interval, lookback=lookback
    )
    part = _part_length(schedule, lower)
    end = now if part is None else min(now, start + part)
    options["filters"] = [
        *validated["filters"],
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [start.isoformat(), end.isoformat()],
            },
        },
    ]
    validate_export_query(schedule.row_type, options, schedule.project_id)
    return options, end


def dispatch_due_exports(*, now=None):
    """Return queued job IDs. First window begins at schedule creation.

    Each window is [last successful window end, this tick), intersected with
    the saved Observe predicates. Dates describe row event time, not ingestion
    time: late-arriving rows older than the watermark are not replayed. After
    a window timed out, the backlog is read in shorter ones, oldest first.
    """
    now = now or timezone.now()
    queued = []
    due = ExportSchedule.objects.filter(enabled=True, project__deleted=False).filter(
        Q(interval="hourly", last_run_at__lte=now - INTERVALS["hourly"])
        | Q(
            interval="hourly",
            last_run_at__isnull=True,
            created_at__lte=now - INTERVALS["hourly"],
        )
        | Q(interval="daily", last_run_at__lte=now - INTERVALS["daily"])
        | Q(
            interval="daily",
            last_run_at__isnull=True,
            created_at__lte=now - INTERVALS["daily"],
        )
    )
    for schedule_id in due.values_list("pk", flat=True).iterator(chunk_size=100):
        with transaction.atomic():
            schedule = (
                ExportSchedule.objects.select_for_update()
                .filter(pk=schedule_id, enabled=True, project__deleted=False)
                .first()
            )
            if schedule is None:
                continue
            lower = schedule.last_run_at or schedule.created_at
            if now < lower + INTERVALS[schedule.interval]:
                continue
            # Hard worker termination or a lost enqueue must not wedge a
            # schedule forever. Failed windows are retried after backoff
            # without moving the watermark.
            stale_before = now - timedelta(seconds=JOB_TIMEOUT_SECONDS + 300)
            active = BulkExportJob.objects.filter(
                schedule=schedule, status__in=["queued", "running"]
            )
            stale = active.filter(
                Q(status="running", started_at__lt=stale_before)
                | Q(status="queued", created_at__lt=stale_before)
            )
            stale_ids = list(stale.values_list("pk", flat=True))
            stale.update(
                status="failed",
                error="Export timed out. The window will be retried.",
                finished_at=now,
                updated_at=now,
            )
            for stale_id in stale_ids:
                forget_warehouse_credentials(stale_id)
            if active.exists():
                continue
            not_before = _retry_not_before(schedule, lower)
            if not_before is not None and now < not_before:
                continue
            retry = _failed_window(schedule, lower)
            if retry is not None:
                # Re-run the failed window exactly: same filters, same upper
                # bound, same run key, so rows that already landed are adopted
                # by the destination instead of loaded again.
                options, window_end = deepcopy(retry.filters), retry.window_end
                destination = deepcopy(schedule.destination)
                if _target_identity(destination) == _target_identity(
                    retry.destination
                ) and not _attempts_spent(schedule, retry):
                    # Same target: the window's rows may have landed there, so
                    # keep its key. The settings and credentials are the
                    # schedule's current ones, never the old job's fields.
                    destination["run_key"] = retry.destination["run_key"]
            else:
                options, window_end = _new_window(schedule, lower, now)
                destination = deepcopy(schedule.destination)
            job_pk = uuid.uuid4()
            if destination.get("type") in WAREHOUSE_TYPES:
                destination.setdefault("run_key", str(job_pk))
            job = BulkExportJob.objects.create(
                id=job_pk,
                project_id=schedule.project_id,
                created_by_id=schedule.created_by_id,
                schedule=schedule,
                row_type=schedule.row_type,
                filters=options,
                format=schedule.format,
                destination=destination,
                fields=deepcopy(schedule.fields),
                compression=schedule.compression,
                encrypted_credentials=bytes(schedule.encrypted_credentials),
                window_end=window_end,
            )
            job_id = str(job.id)
            transaction.on_commit(partial(_enqueue, job_id))
            queued.append(job_id)
    return queued


def complete_scheduled_export(job, *, location, row_count):
    """Publish file and watermark together, using the scheduler's lock order."""
    now = timezone.now()
    with transaction.atomic():
        schedule = (
            ExportSchedule.objects.select_for_update()
            .filter(pk=job.schedule_id)
            .first()
            if job.schedule_id
            else None
        )
        completed = BulkExportJob.objects.filter(pk=job.pk, status="running").update(
            status="completed",
            file_location=location,
            row_count=row_count,
            finished_at=now,
            updated_at=now,
        )
        if (
            completed
            and schedule
            and job.window_end
            and (schedule.last_run_at is None or schedule.last_run_at < job.window_end)
        ):
            schedule.last_run_at = job.window_end
            schedule.save(update_fields=["last_run_at", "updated_at"])
    forget_warehouse_credentials(job.pk)
    return bool(completed)
