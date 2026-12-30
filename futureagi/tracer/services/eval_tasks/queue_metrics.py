"""Deployment-wide eval backlog, read from Postgres for the backend's /metrics.

Every value comes from stored state, not from a counter in this process: the
API runs as several processes and the evals run in the workers, so no single
process can count them. Each replica therefore reports the same numbers, and a
dashboard takes their ``max``, not their ``sum``.

The only labels are status names. No organization, project, task or eval is
named, so the number of series is fixed.

``tracer_eval_logger`` is large. Each read of it starts from the task ids it
needs, which its ``(eval_task_id, ...)`` indexes serve, and each statement stops
after ``STATEMENT_TIMEOUT_MS``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, NamedTuple

from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models import CharField, Count, F, Min, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Cast, Least
from django.utils import timezone

from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.observation_span import EvalEntryStatus, EvalLogger

# Five statements at this limit still fit in Prometheus' default 10 s timeout.
STATEMENT_TIMEOUT_MS = 1_500
# A backlog is counted up to here, so a very large one costs a bounded read.
ENTRY_COUNT_LIMIT = 100_000
FINISHED_WINDOW = timedelta(minutes=5)

ACTIVE_TASK_STATUSES = (EvalTaskStatus.PENDING.value, EvalTaskStatus.RUNNING.value)
FINISHED_ENTRY_STATUSES = (
    EvalEntryStatus.COMPLETED.value,
    EvalEntryStatus.ERRORED.value,
    EvalEntryStatus.SKIPPED.value,
)


class Gauge(NamedTuple):
    """One metric family: its samples by label value, or one under ``None``."""

    name: str
    help: str
    samples: dict[str | None, float]


@contextmanager
def bounded_read() -> Iterator[None]:
    """A transaction whose statements each stop after ``STATEMENT_TIMEOUT_MS``.

    ``SET LOCAL`` ends with the transaction, so the limit never stays on a
    connection that PgBouncer hands to another client.
    """
    with transaction.atomic(using=DEFAULT_DB_ALIAS):
        with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = %s", [STATEMENT_TIMEOUT_MS])
        yield


def _tasks(condition: Q) -> QuerySet[EvalTask]:
    # The default database, not a replica: the statement limit is set there.
    tasks: QuerySet[EvalTask] = (
        EvalTask.no_workspace_objects.using(DEFAULT_DB_ALIAS)
        .filter(condition)
        .order_by()
    )
    return tasks


def _entries(tasks: QuerySet[EvalTask]) -> QuerySet[EvalLogger]:
    """Live entries of ``tasks``. ``eval_task_id`` holds the task's id as text."""
    task_ids = tasks.annotate(text_id=Cast("id", CharField())).values("text_id")
    entries: QuerySet[EvalLogger] = (
        EvalLogger.no_workspace_objects.using(DEFAULT_DB_ALIAS)
        .filter(eval_task_id__isnull=False, eval_task_id__in=task_ids)
        .order_by()
    )
    return entries


def _by_status(
    rows: Iterable[Mapping[str, Any]], statuses: Iterable[str]
) -> dict[str | None, float]:
    """Counts by status, 0 for a status with no row, so no series disappears."""
    samples: dict[str | None, float] = {}
    for status in statuses:
        samples[status] = 0
    for row in rows:
        name = row["status"] if row["status"] in samples else "unknown"
        samples[name] = samples.get(name, 0) + int(row["total"])
    return samples


def read_tasks() -> list[Gauge]:
    rows = _tasks(Q()).values("status").annotate(total=Count("pk"))
    return [
        Gauge(
            "futureagi_eval_tasks",
            "Eval tasks by status.",
            _by_status(rows, EvalTaskStatus.values),
        )
    ]


def read_backlog() -> list[Gauge]:
    active = _tasks(Q(status__in=ACTIVE_TASK_STATUSES))
    entries = _entries(active)

    def count(status: str) -> int:
        return entries.filter(status=status).values("pk")[:ENTRY_COUNT_LIMIT].count()

    now = timezone.now()
    pending_of_task = EvalLogger.no_workspace_objects.filter(
        eval_task_id=Cast(OuterRef("id"), CharField()),
        status=EvalEntryStatus.PENDING.value,
    )
    # Both reads of a task are served by eval_log_pending_due_idx. An entry that
    # never waited: one probe, in the order of that index.
    oldest_fresh = (
        pending_of_task.filter(next_attempt_at__isnull=True)
        .order_by(F("next_attempt_at").asc(nulls_first=True), "created_at", "id")
        .values("created_at")[:1]
    )
    # An entry whose wait is over: only the range of the index that is due.
    oldest_due = (
        pending_of_task.filter(next_attempt_at__lte=now)
        .order_by()
        .values("eval_task_id")
        .annotate(oldest=Min("created_at"))
        .values("oldest")
    )
    # PostgreSQL's LEAST skips a NULL, so a task may have either kind or both.
    oldest = active.annotate(
        oldest_entry=Least(Subquery(oldest_fresh), Subquery(oldest_due))
    ).aggregate(oldest=Min("oldest_entry"))["oldest"]
    age = 0.0
    if oldest is not None:
        age = max(0.0, (now - oldest).total_seconds())
    return [
        Gauge(
            "futureagi_eval_entries_queued",
            "Eval entries of pending and running tasks waiting for a worker, "
            f"counted up to {ENTRY_COUNT_LIMIT}.",
            {None: count(EvalEntryStatus.PENDING.value)},
        ),
        Gauge(
            "futureagi_eval_entries_running",
            "Eval entries of pending and running tasks claimed by a worker, "
            f"counted up to {ENTRY_COUNT_LIMIT}.",
            {None: count(EvalEntryStatus.RUNNING.value)},
        ),
        Gauge(
            "futureagi_eval_oldest_queued_entry_age_seconds",
            "Seconds since the oldest queued eval entry was created, 0 when none "
            "is queued. Entries waiting for another eval's result are left out.",
            {None: age},
        ),
    ]


def read_finished() -> list[Gauge]:
    since = timezone.now() - FINISHED_WINDOW
    # A task that ended inside the window still counts.
    tasks = _tasks(
        Q(status__in=ACTIVE_TASK_STATUSES)
        | Q(end_time__gte=since)
        | Q(updated_at__gte=since)
    )
    rows = (
        _entries(tasks)
        .filter(status__in=FINISHED_ENTRY_STATUSES, updated_at__gte=since)
        .values("status")
        .annotate(total=Count("pk"))
    )
    return [
        Gauge(
            "futureagi_eval_entries_finished_last_5m",
            "Eval entries that finished in the last 5 minutes, by result. "
            "errored includes failed judge calls.",
            _by_status(rows, FINISHED_ENTRY_STATUSES),
        )
    ]


# Read one by one, so a slow read leaves the other numbers in place.
READS: tuple[tuple[str, Callable[[], list[Gauge]]], ...] = (
    ("eval_tasks", read_tasks),
    ("eval_backlog", read_backlog),
    ("eval_finished", read_finished),
)
