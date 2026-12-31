"""Write spans to TrajectDB ``spans``.

A span is one row per project, trace and span id. Sending it again replaces
it when its ``_version`` (the stored row's ``updated_at``) is newer, whatever
else changed, so only a span that moves to another trace or project leaves an
old row to delete.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.errors import TrajectDbError, TrajectDbQueryError
from tracer.services.trajectdb.writers import deletes
from tracer.services.trajectdb.writers.adapter import (
    SEARCH_INDEX_TABLE,
    SPAN_FIELDS,
    AdapterError,
    mark_indexed,
    search_index_row,
    span_row,
    trace_key,
)

if TYPE_CHECKING:
    from tracer.services.trajectdb.client import TrajectDbClient

logger = structlog.get_logger(__name__)

# A request waits this long for one insert; the retried job waits longer.
REQUEST_TIMEOUT_SECONDS = 15.0
# How long a request waits for Temporal to accept a job.
QUEUE_TIMEOUT_SECONDS = 5
# Stored rows read back at a time: each holds a span's full content.
STORED_ROWS_CHUNK = 500
# Span ids per queued job, so its arguments stay a small payload.
_TASK_SPANS = 5000
# How often one insert is split to find the rows the server refuses.
_MAX_REFUSAL_SPLITS = 64
_UNKNOWN_TABLE = 60

# (project id, trace id, span id) of a span that is no longer there.
SpanIdentity = tuple[str, str, str]


def span_fields(span: Any, trace_session_id: Any) -> dict[str, Any]:
    """The stored fields of an ``ObservationSpan`` instance, copied now.

    Reads no foreign key and keeps no model object.
    """
    return deepcopy(
        {
            **{name: getattr(span, name) for name in SPAN_FIELDS},
            "trace_session_id": trace_session_id,
        }
    )


def stored_spans(
    span_ids: Iterable[Any], *, project_id: Any = None
) -> list[dict[str, Any]]:
    """The fields of these spans as the current transaction stores them, with
    their trace's session and name. A span without a trace row is left out."""
    from django.db import models

    from tracer.models.observation_span import ObservationSpan

    ids = list(dict.fromkeys(str(span_id) for span_id in span_ids if span_id))
    if not ids:
        return []
    rows: models.QuerySet[ObservationSpan] = models.QuerySet(
        model=ObservationSpan, using="default"
    ).filter(pk__in=ids)
    if project_id is not None:
        rows = rows.filter(project_id=project_id)
    return [
        {
            **{name: row[name] for name in SPAN_FIELDS},
            "trace_session_id": row["trace__session_id"],
            "trace_name": row["trace__name"],
        }
        for row in rows.order_by().values(
            *SPAN_FIELDS, "trace__session_id", "trace__name"
        )
    ]


def changed_spans(
    spans: Iterable[Mapping[str, Any]], before: Iterable[Mapping[str, Any]]
) -> list[Mapping[str, Any]]:
    """The ``spans`` whose fields differ from those they had ``before``, apart
    from ``updated_at``: an import that changed nothing sends nothing."""
    previous = {span["id"]: span for span in before}
    return [
        span
        for span in spans
        if span["id"] not in previous
        or any(
            value != previous[span["id"]].get(name)
            for name, value in span.items()
            if name != "updated_at"
        )
    ]


def removed_spans(spans: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Copies of ``spans`` marked deleted, for spans Postgres hard-deletes."""
    now = datetime.now(UTC)
    return [{**span, "deleted": True, "updated_at": now} for span in spans]


def _identity(span: Mapping[str, Any]) -> SpanIdentity:
    return (
        str(span["project_id"]),
        trace_key(span["trace_id"]),
        str(span["id"]),
    )


def _left_behind(
    spans: Iterable[Mapping[str, Any]], previous: Iterable[Mapping[str, Any]]
) -> list[SpanIdentity]:
    """Old identities of the ``spans`` that moved to another trace or project."""
    now_at = {str(span["id"]): _identity(span) for span in spans}
    return [
        old
        for old in map(_identity, previous)
        if old[2] in now_at and now_at[old[2]] != old
    ]


def _refuses_rows(error: TrajectDbError) -> bool:
    """Whether the rows are at fault, so that fewer of them can be stored.

    Mirrors ``refusesRows`` in the collector. A row over the client's size
    limit is refused before it is sent, so it has a class but no status.
    """
    if error.error_class == "payload_too_large":
        return True
    return (
        error.status in (400, 422)
        and error.error_class != "not_found"
        and error.code != _UNKNOWN_TABLE
    )


def insert_span_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    client: TrajectDbClient | None = None,
    timeout_seconds: float | None = None,
) -> int:
    """Insert ``adapter.span_row`` rows and return how many are stored.

    The server refuses a whole insert for one row it cannot read. The insert is
    then sent in halves, down to the rows at fault, which are logged and left
    out: sending them again cannot succeed. Raises when nothing was stored.
    """
    client = client or get_trajectdb_client()
    splits = _MAX_REFUSAL_SPLITS
    refused = 0
    last_error: TrajectDbError | None = None

    def send(part: Sequence[Mapping[str, Any]]) -> int:
        nonlocal splits, refused, last_error
        try:
            return client.insert_rows("spans", part, timeout_seconds=timeout_seconds)
        except TrajectDbQueryError as error:
            if not _refuses_rows(error):
                raise
            if len(part) == 1 or splits <= 0:
                refused += len(part)
                last_error = error
                return 0
        splits -= 1
        middle = len(part) // 2
        return send(part[:middle]) + send(part[middle:])

    stored = send(rows) if rows else 0
    if last_error is not None:
        # Counts and the error class only: a refusal can quote span content.
        logger.error(
            "trajectdb_span_rows_refused",
            n_refused=refused,
            n_stored=stored,
            error_type=type(last_error).__name__,
            error_code=last_error.code,
        )
        if not stored:
            raise last_error
    return stored


def index_span_rows(
    rows: Sequence[dict[str, Any]],
    *,
    client: TrajectDbClient | None = None,
    timeout_seconds: float | None = None,
) -> int:
    """Put the texts of ``adapter.span_row`` rows in ``span_search_index``, mark
    the rows whose texts are whole there, and return how many are.

    Call it before the rows are inserted: a span may say that it is indexed only
    once it is. A failure is logged and marks nothing, and those spans are then
    searched one by one, slowly but just as well.
    """
    if not rows:
        return 0
    indexed = [search_index_row(row) for row in rows]
    try:
        (client or get_trajectdb_client()).insert_rows(
            SEARCH_INDEX_TABLE,
            [row for row, _ in indexed],
            timeout_seconds=timeout_seconds,
        )
    except TrajectDbError as error:
        logger.warning(
            "trajectdb_spans_not_indexed",
            n_spans=len(rows),
            error_type=type(error).__name__,
            error_code=error.code,
        )
        return 0
    whole = [row for row, (_, is_whole) in zip(rows, indexed, strict=True) if is_whole]
    for row in whole:
        mark_indexed(row)
    return len(whole)


def write_spans(
    spans: Iterable[Mapping[str, Any]],
    *,
    moved: Iterable[SpanIdentity] = (),
    late: bool = False,
    client: TrajectDbClient | None = None,
    timeout_seconds: float | None = None,
) -> int:
    """Write stored spans (``span_fields`` or ``stored_spans``) and return how
    many live ones were stored. Raises ``TrajectDbError``.

    Spans that a sender sent may be ``late``: those of a trace deleted since are
    left out (``without_deleted_traces``).

    A span marked deleted is erased, and so are the ``moved`` identities, once
    the live rows are in. A span that cannot be converted is logged and left
    out; the rest of the batch is written.

    What a span names of a simulation call is recorded before the span is
    stored. When that fails nothing is stored: a span whose name is not on
    record would give its recording away once it is replaced.
    """
    from tracer.services.simulation_recordings import PROVENANCE_TABLE, provenance_row

    client = client or get_trajectdb_client()
    if late:
        spans = without_deleted_traces(
            spans, client=client, timeout_seconds=timeout_seconds
        )
    now = time.time_ns()
    rows: list[dict[str, Any]] = []
    named: list[dict[str, Any]] = []
    gone = list(moved)
    skipped = 0
    for span in spans:
        if span.get("deleted"):
            gone.append(_identity(span))
            continue
        try:
            row = span_row(span, ingested_at_ns=now)
        except AdapterError:
            skipped += 1
            continue
        rows.append(row)
        if name := provenance_row(row, span):
            named.append(name)
    if skipped:
        logger.error("trajectdb_spans_not_convertible", n_spans=skipped)
    if named:
        client.insert_rows(PROVENANCE_TABLE, named, timeout_seconds=timeout_seconds)
    index_span_rows(rows, client=client, timeout_seconds=timeout_seconds)
    stored = insert_span_rows(rows, client=client, timeout_seconds=timeout_seconds)
    deletes.delete_spans(gone, client=client)
    return stored


def without_deleted_traces(
    spans: Iterable[Mapping[str, Any]],
    *,
    client: TrajectDbClient | None = None,
    timeout_seconds: float | None = None,
) -> list[Mapping[str, Any]]:
    """``spans`` without the late ones: those of a trace that was deleted, which
    storing them would bring back. Postgres does not know every deleted trace,
    since one the collector stored has no row there.

    A span that is itself marked deleted is kept: writing it erases it. Raises
    ``TrajectDbError`` when TrajectDB cannot say; then nothing may be stored.
    """
    spans = list(spans)
    gone = deletes.tombstoned_traces(
        {_identity(span)[:2] for span in spans if not span.get("deleted")},
        timeout_ms=int((timeout_seconds or REQUEST_TIMEOUT_SECONDS) * 1000),
        client=client,
    )
    if not gone:
        return spans
    kept = [
        span for span in spans if span.get("deleted") or _identity(span)[:2] not in gone
    ]
    # Counts only: never log raw span payloads or ids.
    logger.warning(
        "trajectdb_late_spans_of_deleted_traces_dropped",
        n_spans=len(spans) - len(kept),
        n_traces=len(gone),
    )
    return kept


def store_spans(
    spans: Iterable[Mapping[str, Any]],
    *,
    previous: Iterable[Mapping[str, Any]] = (),
) -> bool:
    """Write spans Postgres has committed; queue a retried job if that fails.
    A late span of a deleted trace is not written.

    ``previous`` are the fields the spans had before, for those that moved to
    another trace or project. Returns whether they are stored now. Raises only
    when neither TrajectDB nor the queue took them.
    """
    spans = list(spans)
    if not spans:
        return True
    moved = _left_behind(spans, previous)
    try:
        write_spans(
            spans, moved=moved, late=True, timeout_seconds=REQUEST_TIMEOUT_SECONDS
        )
        return True
    except TrajectDbError as error:
        logger.warning(
            "trajectdb_spans_write_queued",
            n_spans=len(spans),
            error_type=type(error).__name__,
        )
        # Postgres no longer has a hard-deleted span to read back.
        gone = [_identity(span) for span in spans if span.get("deleted")]
        _queue_resend([str(span["id"]) for span in spans], [*moved, *gone], error)
        return False


def _queue_resend(
    span_ids: list[str], moved: list[SpanIdentity], error: TrajectDbError
) -> None:
    from tracer.tasks.span_tombstones import store_spans_task

    for start in range(0, len(span_ids), _TASK_SPANS):
        try:
            store_spans_task.apply_async(
                args=[
                    span_ids[start : start + _TASK_SPANS],
                    [list(identity) for identity in moved] if start == 0 else [],
                ],
                dispatch_timeout_seconds=QUEUE_TIMEOUT_SECONDS,
            )
        except Exception as queue_error:
            logger.error(
                "trajectdb_spans_not_stored",
                n_spans=len(span_ids) - start,
                error_type=type(queue_error).__name__,
            )
            raise error from queue_error


def store_spans_on_commit(
    spans: Iterable[Mapping[str, Any]],
    *,
    previous: Iterable[Mapping[str, Any]] = (),
) -> None:
    """``store_spans`` once the caller's transaction commits; at once outside
    one. A write that rolls back sends nothing."""
    from django.db import transaction

    spans, previous = list(spans), list(previous)
    if spans:
        transaction.on_commit(lambda: store_spans(spans, previous=previous))


def store_stored_spans_on_commit(
    span_ids: Iterable[Any], *, previous: Iterable[Mapping[str, Any]] = ()
) -> None:
    """``store_spans_on_commit`` for spans named by id: their rows are read
    back after the commit, ``STORED_ROWS_CHUNK`` at a time."""
    from django.db import transaction

    ids = list(dict.fromkeys(str(span_id) for span_id in span_ids if span_id))
    previous = list(previous)

    def store() -> None:
        for start in range(0, len(ids), STORED_ROWS_CHUNK):
            store_spans(
                stored_spans(ids[start : start + STORED_ROWS_CHUNK]), previous=previous
            )

    if ids:
        transaction.on_commit(store)


def resend_spans(span_ids: Iterable[Any], moved: Iterable[Sequence[str]] = ()) -> int:
    """Send what Postgres holds of these spans now; the body of
    ``store_spans_task``. Raises, so the job is retried. Repeating it is
    harmless: an equal or older ``_version`` changes nothing."""
    ids = list(dict.fromkeys(str(span_id) for span_id in span_ids if span_id))
    current: set[SpanIdentity] = set()
    stored = 0
    for start in range(0, len(ids), STORED_ROWS_CHUNK):
        spans = stored_spans(ids[start : start + STORED_ROWS_CHUNK])
        current.update(_identity(span) for span in spans if not span["deleted"])
        # The trace can have been deleted since the job was queued.
        stored += write_spans(spans, late=True)
    # A span can have moved back since the job was queued.
    old = [(str(project), str(trace), str(span)) for project, trace, span in moved]
    deletes.delete_spans([identity for identity in old if identity not in current])
    return stored


__all__ = [
    "changed_spans",
    "index_span_rows",
    "insert_span_rows",
    "removed_spans",
    "resend_spans",
    "span_fields",
    "store_spans",
    "store_spans_on_commit",
    "store_stored_spans_on_commit",
    "stored_spans",
    "without_deleted_traces",
    "write_spans",
]
