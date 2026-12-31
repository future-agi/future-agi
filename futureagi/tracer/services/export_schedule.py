"""Serialize due-window claims; only a successful upload advances the watermark."""

import uuid
from copy import deepcopy
from datetime import datetime, timedelta
from functools import partial

import structlog
from django.db import transaction
from django.db.models import F, Max, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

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

logger = structlog.get_logger(__name__)

INTERVALS = {"hourly": timedelta(hours=1), "daily": timedelta(days=1)}

# A row belongs to the window it started in but is stored only once it ends, and
# a window is never read twice. So a window ends this long before it is read:
# rows that started near its end have arrived by then.
SETTLE_DELAY = timedelta(minutes=15)

# An attempt that ran and failed is repeated after this long, not on every
# tick: each attempt reads the whole window again. Every further failure doubles
# the wait, up to a day or less (``_longest_wait``). Saving the schedule tries it
# again at once.
RETRY_DELAY = timedelta(minutes=15)
MAX_RETRY_DELAY = timedelta(days=1)
MAX_RETRY_DOUBLINGS = 10

INVALID_SCHEDULE_MESSAGE = (
    "The saved filters of this schedule are no longer valid. Delete it and create "
    "a new one from the view."
)
# A window that timed out is read in parts this many times shorter.
SPLIT_FACTOR = 4
MIN_PART = timedelta(minutes=1)

# Scheduled windows that one organization, and all of them together, may have
# queued or running at once. An export can take an hour of a queue it shares with
# voice calls and experiments, and a small installation has 8 places on it.
MAX_ORG_ACTIVE_WINDOWS = 4
MAX_ACTIVE_WINDOWS = 20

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


def _longest_wait(schedule):
    """A day, or half of the schedule's lookback where that is shorter: a longer
    wait would let rows fall out of the next window (``window_start``)."""
    try:
        _, lookback = split_relative_window(schedule.filters)
    except ValueError:
        lookback = None
    if lookback is None:
        return MAX_RETRY_DELAY
    return min(max(lookback / 2, INTERVALS[schedule.interval]), MAX_RETRY_DELAY)


def _waits_to_retry(schedule, now, lower=None):
    """Whether the last attempt ran and failed too recently to repeat it.

    A timed-out window is not repeated, a job that never started cost
    nothing, failures before the last success (``window_end <= lower``) do
    not delay the next attempt, and a schedule edited since may have been put
    right: none waits.
    """
    lower = (
        lower if lower is not None else (schedule.last_run_at or schedule.created_at)
    )
    jobs = BulkExportJob.objects.filter(
        Q(window_end__gt=lower) | Q(window_end__isnull=True),
        schedule=schedule,
    )
    latest = jobs.order_by("-created_at").first()
    if (
        latest is None
        or latest.status != "failed"
        or latest.error == EXPORT_TIMED_OUT_MESSAGE
        or latest.started_at is None
    ):
        return False
    last_finished = latest.finished_at or latest.created_at
    if schedule.updated_at > last_finished:
        return False
    # A completed window and an edit both save the schedule, so these are the
    # failures since the last success or change. Bounded: the exponent is
    # capped, so never count more rows than that.
    failed = jobs.filter(
        Q(finished_at__gte=schedule.updated_at)
        | Q(finished_at__isnull=True, created_at__gte=schedule.updated_at),
        status="failed",
        started_at__isnull=False,
    ).exclude(error=EXPORT_TIMED_OUT_MESSAGE)
    failures = len(failed.values_list("pk", flat=True)[: MAX_RETRY_DOUBLINGS + 1])
    if failures == 0:
        return False
    delay = RETRY_DELAY * 2 ** min(failures - 1, MAX_RETRY_DOUBLINGS)
    return bool(now < last_finished + min(delay, _longest_wait(schedule)))


def _has_place(schedule, stale_before):
    """Whether one more window may be queued now; if not, it stays due.

    A job past its own time limit is dead and holds no place.
    """
    active = BulkExportJob.objects.filter(
        Q(status="running", started_at__gte=stale_before)
        | Q(status="queued", created_at__gte=stale_before),
        schedule__isnull=False,
    )
    organization_id = schedule.project.organization_id
    return (
        active.count() < MAX_ACTIVE_WINDOWS
        and active.filter(project__organization_id=organization_id).count()
        < MAX_ORG_ACTIVE_WINDOWS
    )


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


def _new_window(schedule, lower, settled):
    # Legacy schedules (no relative window) keep any saved absolute
    # range as an ordinary predicate, exactly as before.
    options, lookback = split_relative_window(deepcopy(schedule.filters))
    validated = validate_export_query(schedule.row_type, options, schedule.project_id)
    start = window_start(
        watermark=lower, now=settled, interval=schedule.interval, lookback=lookback
    )
    part = _part_length(schedule, lower)
    end = settled if part is None else min(settled, start + part)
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


def next_run_at(schedule: ExportSchedule) -> datetime | None:
    """When the next window is due, or None while the schedule is off. In the
    past while a due window waits to be repeated or for a place to run."""
    if not schedule.enabled:
        return None
    lower = schedule.last_run_at or schedule.created_at
    return lower + INTERVALS[schedule.interval] + SETTLE_DELAY


def _record_invalid(schedule, now, window_end):
    """A failed attempt for a schedule that cannot run, so that its list shows
    why and the retry rule spaces out the next check."""
    BulkExportJob.objects.create(
        project_id=schedule.project_id,
        created_by_id=schedule.created_by_id,
        schedule=schedule,
        row_type=schedule.row_type,
        filters=deepcopy(schedule.filters),
        format=schedule.format,
        destination=deepcopy(schedule.destination),
        fields=deepcopy(schedule.fields),
        compression=schedule.compression,
        window_end=window_end,
        status="failed",
        error=INVALID_SCHEDULE_MESSAGE,
        started_at=now,
        finished_at=now,
    )


def _queue_due_window(schedule_id, now):
    """Queue the schedule's next window and return its job ID, or None."""
    settled = now - SETTLE_DELAY
    with transaction.atomic():
        schedule = (
            ExportSchedule.objects.select_for_update(of=("self",))
            .filter(pk=schedule_id, enabled=True, project__deleted=False)
            .first()
        )
        if schedule is None:
            return None
        lower = schedule.last_run_at or schedule.created_at
        if settled < lower + INTERVALS[schedule.interval]:
            return None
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
        if (
            active.exists()
            or _waits_to_retry(schedule, now, lower)
            or not _has_place(schedule, stale_before)
        ):
            return None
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
            try:
                options, window_end = _new_window(schedule, lower, settled)
            except (ValidationError, ValueError):
                _record_invalid(schedule, now, settled)
                return None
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
        return job_id


def dispatch_due_exports(*, now=None):
    """Return queued job IDs. First window begins at schedule creation.

    Each window is [last successful window end, this tick less SETTLE_DELAY),
    intersected with the saved Observe predicates. Dates describe row event
    time, not ingestion time: late-arriving rows older than the watermark are
    not replayed. After a window timed out, the backlog is read in shorter
    ones, oldest first. A deleted project's schedules never run. A window with
    no place to run (``_has_place``) stays due for a later tick.
    """
    now = now or timezone.now()
    queued = []
    settled = now - SETTLE_DELAY
    due = ExportSchedule.objects.filter(enabled=True, project__deleted=False).filter(
        Q(interval="hourly", last_run_at__lte=settled - INTERVALS["hourly"])
        | Q(
            interval="hourly",
            last_run_at__isnull=True,
            created_at__lte=settled - INTERVALS["hourly"],
        )
        | Q(interval="daily", last_run_at__lte=settled - INTERVALS["daily"])
        | Q(
            interval="daily",
            last_run_at__isnull=True,
            created_at__lte=settled - INTERVALS["daily"],
        )
    )
    # Longest without an attempt first: where places are short, every schedule
    # gets its turn, also beside one that keeps timing out.
    turns = due.annotate(last_attempt=Max("jobs__created_at")).order_by(
        F("last_attempt").asc(nulls_first=True), "created_at"
    )
    for schedule_id in turns.values_list("pk", flat=True).iterator(chunk_size=100):
        try:
            job_id = _queue_due_window(schedule_id, now)
        except Exception as exc:  # noqa: BLE001 - one schedule must not stop the ones after it
            # The class only: a message may carry filter values.
            logger.warning(
                "export_schedule_dispatch_failed",
                schedule_id=str(schedule_id),
                error_class=type(exc).__name__,
            )
            continue
        if job_id is not None:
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
