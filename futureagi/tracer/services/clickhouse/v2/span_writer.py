"""Post-commit PG span snapshots -> v2 ClickHouse spans, without legacy CDC.

Callers capture the rows, or only their ids, inside their PG transaction and
schedule the mirror with on_commit. Versions come from the saved PG revision,
not callback time: retries are idempotent and a delayed older callback cannot
beat a newer update, so a PG write that changes a span also moves its
``updated_at``. Callers check
``span_dual_write_enabled`` before capturing, so nothing is copied while the
legacy chain still feeds ``spans``. Like the trace/curated writers this is
best-effort; failures are logged, and PG retains the rows for reconciliation.
"""

import os
import sys
from copy import deepcopy
from datetime import UTC, datetime

import structlog
from django.db import DatabaseError, InterfaceError, models, transaction

from tracer.services.clickhouse.v2 import trace_writer
from tracer.services.clickhouse.v2.adapter import (
    CH_INSERT_COLUMNS,
    EXPECTED_PG_COLUMNS,
    AdapterError,
    adapt,
    row_to_tuple,
    split_by_partition_day,
)

log = structlog.get_logger("ch25.span_writer")
_COLUMNS = (*CH_INSERT_COLUMNS, "_version")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# Stored rows read back per insert: each holds a span's full content.
_STORED_ROWS_CHUNK = 500
# Trace ids per tombstone call. The ids are inlined into each statement, and
# ClickHouse parses at most max_query_size (256 KiB) of one (span_reader
# binds 2,500 ids for the same reason).
_TOMBSTONE_TRACE_CHUNK = 1000
# Trace ids per queued tombstone task, so its arguments stay a small payload.
_TOMBSTONE_TASK_TRACES = 5000
# How long a request waits for Temporal to accept a tombstone task.
_QUEUE_TIMEOUT_SECONDS = 5
# Membership pages one session tombstone run reads per session id before it
# hands the rest to a retry. This bounds traces per run, not spans: a page's
# traces are tombstoned with no span cap, so a very large session can still
# run past the activity time limit.
_SESSION_TOMBSTONE_PAGES = 20


class SpansStillLive(RuntimeError):
    """Spans of deleted traces were still live after their tombstones."""


def span_dual_write_enabled():
    """Mirror PG spans while the legacy CDC chain is dropped (this writer
    replaces it) or when CH25_SPAN_DUAL_WRITE is set. An explicit value wins,
    independently of the trace flag."""
    explicit = os.getenv("CH25_SPAN_DUAL_WRITE")
    return trace_writer._truthy(
        explicit if explicit is not None else os.getenv("CH25_DROP_LEGACY_CDC_CHAIN")
    )


def span_to_pg_row(span, trace_session_id):
    """Capture adapter fields without lazy FK lookups or retaining model objects."""
    return deepcopy(
        {
            **{
                name: getattr(span, name)
                for name in EXPECTED_PG_COLUMNS
                if name != "trace_session_id"
            },
            "trace_session_id": trace_session_id,
        }
    )


def stored_span_rows(span_ids, *, project_id=None):
    """Adapter rows of these spans as the current transaction stores them.

    For writers whose in-memory spans can differ from what PG kept. Each row
    takes its trace's session id from the same query; a span whose trace row
    is missing is left out.

    Best-effort: the read runs in its own savepoint, so a database error
    neither aborts the caller's transaction nor fails its write. It is logged
    with counts and the error class only, and ``None`` is returned: the
    caller then sends nothing for that write, since a partial read could
    leave a moved span under two keys.
    """
    from tracer.models.observation_span import ObservationSpan

    ids = list(dict.fromkeys(str(span_id) for span_id in span_ids if span_id))
    if not ids:
        return []
    columns = [name for name in EXPECTED_PG_COLUMNS if name != "trace_session_id"]
    rows: models.QuerySet[ObservationSpan] = models.QuerySet(
        model=ObservationSpan, using="default"
    )
    rows = rows.filter(pk__in=ids)
    if project_id is not None:
        rows = rows.filter(project_id=project_id)
    try:
        with transaction.atomic(using="default"):
            return [
                {
                    **{name: row[name] for name in columns},
                    "trace_session_id": row["trace__session_id"],
                }
                for row in rows.order_by().values(*columns, "trace__session_id")
            ]
    except (DatabaseError, InterfaceError) as exc:
        log.warning(
            "span_dual_write_read_failed",
            n_spans=len(ids),
            error_type=type(exc).__name__,
        )
        return None


def changed_span_rows(rows, previous_spans):
    """The ``rows`` whose stored content differs from their pre-image.

    ``updated_at`` is left out of the comparison. The insert-time rollups on
    ``spans`` count every insert, so a replay that changed nothing is not sent.
    """
    previous = {row["id"]: row for row in previous_spans}
    return [
        row
        for row in rows
        if row["id"] not in previous
        or any(
            value != previous[row["id"]].get(name)
            for name, value in row.items()
            if name != "updated_at"
        )
    ]


def deleted_span_rows(rows):
    """Copies of ``rows`` marked deleted, versioned now, for spans PG removed."""
    now = datetime.now(UTC)
    return [{**row, "deleted": True, "updated_at": now} for row in rows]


def mirror_stored_spans_on_commit(span_ids, *, previous_spans=()):
    """Mirror the stored rows of these spans to ClickHouse ``spans`` after commit.

    Only the ids are held until the caller's transaction commits, so a write
    that rolls back sends nothing. The rows are then read back,
    ``_STORED_ROWS_CHUNK`` at a time, and each chunk is one insert, so the
    mirror carries what PG stored, versioned by its ``updated_at``, and holds
    one chunk at a time. ``previous_spans`` are pre-images whose old identity
    is retired (``mirror_spans_to_clickhouse``). Outside a transaction the rows
    are read and sent at once. Nothing is read while the flag is off.
    """
    if not span_dual_write_enabled():
        return
    ids = list(dict.fromkeys(str(span_id) for span_id in span_ids if span_id))
    if not ids:
        return
    previous = list(previous_spans)

    def mirror():
        for start in range(0, len(ids), _STORED_ROWS_CHUNK):
            rows = stored_span_rows(ids[start : start + _STORED_ROWS_CHUNK])
            if rows:
                mirror_spans_to_clickhouse(rows, previous_spans=previous)

    transaction.on_commit(mirror)


def retire_trace_spans_on_commit(project_id, trace_ids):
    """After the PG soft delete of these traces commits, queue their tombstones.

    A PG soft delete is a queryset update, so no mirrored row carries it. The
    commit callback only queues ``tombstone_trace_spans_task``, one per
    ``_TOMBSTONE_TASK_TRACES`` trace ids, and reads nothing from ClickHouse on
    the request thread. The task (``tombstone_trace_spans``) reads the traces'
    live spans through ``collector_tombstones`` and writes ``is_deleted`` rows
    at a newer version, so the deleted spans leave Observe once it runs; the
    worker retries a run that fails. A task that cannot be queued is logged
    with counts only, and the PG delete stands. Nothing is queued while the
    flag is off.
    """
    if not span_dual_write_enabled():
        return
    ids = list(dict.fromkeys(str(trace_id) for trace_id in trace_ids if trace_id))
    if not ids:
        return
    project = str(project_id)

    def retire():
        _queue_tombstones(project, ids)

    transaction.on_commit(retire)


def _queue_tombstones(project_id, trace_ids):
    from tracer.tasks.span_tombstones import tombstone_trace_spans_task

    for start in range(0, len(trace_ids), _TOMBSTONE_TASK_TRACES):
        chunk = trace_ids[start : start + _TOMBSTONE_TASK_TRACES]
        try:
            tombstone_trace_spans_task.apply_async(
                args=[project_id, chunk],
                dispatch_timeout_seconds=_QUEUE_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - best-effort; the PG delete stands
            log.error(
                "span_dual_write_tombstone_not_queued",
                n_traces=len(chunk),
                error_type=type(exc).__name__,
            )


def tombstone_trace_spans(project_id, trace_ids):
    """Write ``is_deleted`` rows for every live ClickHouse span of these traces.

    The body of ``tombstone_trace_spans_task``: ``_TOMBSTONE_TRACE_CHUNK``
    traces per ``collector_tombstones`` call, each paged through with no cap,
    so a delete of any size leaves no live span. The traces' own ``traces``
    rows are marked deleted first, for what reads that table
    (``collector_tombstones.tombstone_trace_rows``). Each chunk's live spans
    are counted again after its tombstones are written; any still live (rows
    the reads did not see yet) count as a failure (``SpansStillLive``). A
    failure is logged with counts and the error class only, then raised without
    its message (a ClickHouse error can quote span content) so the worker
    retries the task. A retry is idempotent: a span or trace row already
    tombstoned is no longer live. Returns the number of span tombstones
    written.
    """
    from tracer.services.clickhouse.v2 import collector_tombstones

    ids = list(dict.fromkeys(str(trace_id) for trace_id in trace_ids if trace_id))
    written = 0
    for start in range(0, len(ids), _TOMBSTONE_TRACE_CHUNK):
        chunk = ids[start : start + _TOMBSTONE_TRACE_CHUNK]
        try:
            # Before the spans: a session delete's retry finds its traces by
            # their live spans, so a trace row left for after them would never
            # be marked once that write had failed.
            collector_tombstones.tombstone_trace_rows(project_id, chunk)
            written += collector_tombstones.tombstone_spans(
                project_id, chunk, limit=sys.maxsize
            )
            # A read on a replica that lacks some rows yet, or a mirror insert
            # that lands after the read, leaves spans live with no error. Check
            # and raise, so the worker retries once those rows are visible.
            if collector_tombstones.live_span_counts(project_id, chunk):
                raise SpansStillLive
        except Exception as exc:  # noqa: BLE001 - raised again without the message
            log.warning(
                "span_dual_write_tombstone_failed",
                n_traces=len(ids),
                n_spans=written,
                error_type=type(exc).__name__,
            )
            raise RuntimeError("span tombstones were not written") from None
    return written


def retire_session_spans_on_commit(project_id, session_ids):
    """After a CH-only session delete commits, queue tombstones for its traces.

    Only the CH-only (collector) session delete calls this; the PG session
    delete keeps its flag-gated ``retire_trace_spans_on_commit``. A CH-only
    session has no PG ``TraceSession`` and its delete may leave remapped alias
    or ClickHouse-linked traces behind, so without tombstones the deleted
    session stays in the span-derived reads (list, count, export). Hence this
    is not gated on the span dual-write flag, only on ClickHouse being
    configured. Every live ClickHouse trace of the session is tombstoned and
    any matching Postgres ``Trace`` row of the project is soft-deleted too, so
    trace list and trace detail stay in agreement. As with traces, the commit
    callback only queues ``tombstone_session_spans_task``: membership is read
    and tombstones are written in the retried worker, never on the request.
    """
    from tracer.services.clickhouse.v2 import collector_tombstones

    if not collector_tombstones.clickhouse_reads_enabled():
        return
    ids = list(dict.fromkeys(str(sid) for sid in session_ids if sid))
    if not ids:
        return
    project = str(project_id)

    def retire():
        from tracer.tasks.span_tombstones import tombstone_session_spans_task

        try:
            tombstone_session_spans_task.apply_async(
                args=[project, ids],
                dispatch_timeout_seconds=_QUEUE_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - best-effort; the PG delete stands
            log.error(
                "session_span_tombstone_not_queued",
                n_sessions=len(ids),
                error_type=type(exc).__name__,
            )

    transaction.on_commit(retire)


def tombstone_session_spans(project_id, session_ids):
    """Tombstone every live ClickHouse span of the traces in these sessions
    and soft-delete any matching Postgres ``Trace`` rows of the project.

    The body of ``tombstone_session_spans_task``. Each id is widened to its
    ``trace_session_id_remap`` group (collector spans may carry a new id while
    the session was deleted under its survivor id). Membership is the public
    session delete's (``clickhouse_session_trace_ids``), read a page of
    ``_TOMBSTONE_TASK_TRACES`` at a time; tombstoned traces drop out of the
    next page. Matching Postgres ``Trace`` rows are soft-deleted before their
    ClickHouse spans are tombstoned so a transient Postgres failure retries
    while ClickHouse still reports the session's trace ids. A full page that
    repeats the previous one (a lagging replica) or a session still holding
    traces after ``_SESSION_TOMBSTONE_PAGES`` pages raises, so the worker
    retries later and continues where it stopped. Failures are logged with
    counts and the error class only and raised without their message. Returns
    the number of tombstones written.
    """
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.public_query.session_traces import (
        clickhouse_session_trace_ids,
    )
    from tracer.services.trace_delete import soft_delete_project_traces

    ids = list(dict.fromkeys(str(sid) for sid in session_ids if sid))
    written = 0
    try:
        with get_reader() as reader:
            groups = reader.remap_groups("trace_session_id_remap", ids)
        # The members of every touched group: the survivor and its aliases.
        survivors = {groups.get(sid, sid) for sid in ids}
        aliases = {raw for raw, survivor in groups.items() if survivor in survivors}
        members = sorted(set(ids) | aliases)
        for session_id in members:
            previous: list[str] = []
            for _ in range(_SESSION_TOMBSTONE_PAGES):
                trace_ids = sorted(
                    clickhouse_session_trace_ids(
                        project_id, session_id, _TOMBSTONE_TASK_TRACES
                    )
                )
                if not trace_ids:
                    break
                if trace_ids == previous:
                    raise RuntimeError("session tombstones are not visible yet")
                soft_delete_project_traces(
                    project_id,
                    trace_ids=trace_ids,
                    session_ids=[session_id],
                )
                written += tombstone_trace_spans(project_id, trace_ids)
                if len(trace_ids) < _TOMBSTONE_TASK_TRACES:
                    break
                previous = trace_ids
            else:
                raise RuntimeError("session still holds traces")
        soft_delete_project_traces(project_id, session_ids=members)
    except Exception as exc:  # noqa: BLE001 - raised again without the message
        log.warning(
            "session_span_tombstone_failed",
            n_sessions=len(ids),
            n_spans=written,
            error_type=type(exc).__name__,
        )
        raise RuntimeError("session span tombstones were not written") from None
    return written


def _version(row):
    # PG stores microseconds. Integer arithmetic avoids float timestamp rounding.
    delta = row.updated_at - _EPOCH
    return (
        (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    ) * 1000


def _sort_key(row):
    # Mirrors the table ORDER BY, including its time bucket/partition.
    return (
        row.project_id,
        row.observation_type,
        row.service_name,
        row.start_time.replace(minute=0, second=0, microsecond=0),
        row.trace_id,
        row.id,
    )


def _reader_identity(row):
    # What the trace-detail and trace-root reads group a span by: the sort key
    # with the exact start_time, not its hour. A move inside the hour keeps the
    # sort key but leaves the old identity live until a background merge.
    return (
        row.project_id,
        row.observation_type,
        row.service_name,
        row.start_time,
        row.trace_id,
        row.id,
    )


def mirror_spans_to_clickhouse(spans, *, previous_spans=()):
    """Insert committed adapter rows with explicit ReplacingMergeTree versions.

    Retire the old identity when an update changes any part of it (exact
    start_time, trace, type or service); otherwise a synthetic root whose
    earliest child changed would appear twice, even inside the same hour.
    An explicit span flag overrides the cutover default independently of traces.
    A row the adapter cannot convert is skipped, not the batch. A pre-image it
    cannot convert leaves its old key in place; the current row is still sent.
    """
    if not span_dual_write_enabled():
        return True
    rows = []
    # Set when a retired row shares its live row's sort key (a move inside
    # the hour). Insert-time dedup (optimize_on_insert) keeps one row per sort
    # key of a block and would drop that tombstone, so such a batch is sent
    # with the dedup off; the tombstone and its live row stay one insert.
    # Other batches are sent exactly as before.
    same_key_retired = False
    skipped = 0
    unretired = 0
    try:
        previous = {row["id"]: row for row in previous_spans}
        for pg_row in spans:
            try:
                current = adapt(pg_row)
            except AdapterError:
                skipped += 1
                continue
            version = _version(current)
            old_pg_row = previous.get(pg_row["id"])
            if old_pg_row is not None:
                try:
                    old = adapt(old_pg_row)
                except AdapterError:
                    unretired += 1
                else:
                    if _reader_identity(old) != _reader_identity(current):
                        # One below the live row, which stays the newest
                        # version of the span id, and still above the old
                        # row (a PG revision moves updated_at by >= 1 us).
                        old.is_deleted = 1
                        if _sort_key(old) == _sort_key(current):
                            same_key_retired = True
                        rows.append((*row_to_tuple(old), version - 1))
            rows.append((*row_to_tuple(current), version))
        # Counts only: the rows hold span content. PG keeps them.
        if skipped:
            log.warning("span_dual_write_rows_skipped", n_rows=skipped)
        if unretired:
            log.warning("span_dual_write_previous_rows_skipped", n_rows=unretired)
        # One insert per block of at most MAX_PARTITION_DAYS_PER_INSERT
        # start_time days: ClickHouse refuses a block that touches more daily
        # partitions. A batch of fewer days (nearly every batch) is one
        # insert, as before; a same-key tombstone shares its live row's day,
        # so it stays in its live row's block.
        for block in split_by_partition_day(rows):
            if same_key_retired:
                trace_writer.insert_rows(
                    "spans",
                    block,
                    list(_COLUMNS),
                    settings=trace_writer.NO_INSERT_DEDUP,
                )
            else:
                trace_writer.insert_rows("spans", block, list(_COLUMNS))
        return True
    except Exception as exc:  # noqa: BLE001 - best-effort by design
        # Best-effort: PG keeps the spans. Nothing re-sends a batch that failed
        # twice. ch25_doctor --fix copies back spans ClickHouse lacks: it heals
        # the days with fewer live spans than PG. It does not repair a failed
        # update, whose old row stays until the span's next write, or an old
        # key whose tombstone was in the batch, which stays live. The log
        # carries the row count and the error class, never the message: a
        # ClickHouse error or a traceback's frames can quote span content.
        log.warning(
            "span_dual_write_failed", n_rows=len(rows), error_type=type(exc).__name__
        )
        trace_writer._reset_client()
        return False
