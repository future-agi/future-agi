"""Tombstones for traces that exist only in ClickHouse.

Collector ingest writes spans to ClickHouse and no Postgres ``Trace`` row, so
the Postgres soft delete cannot see these traces. This module reads a
project's live spans for the given trace ids and writes ``is_deleted=1`` rows
with a newer ``_version`` through the span writer's insert primitive
(``trace_writer.insert_rows``), the same one the Postgres mirror uses. It only
inserts: no raw ``DELETE`` or ``ALTER`` ever reaches ClickHouse, so the hard
erase guard has nothing to refuse.

Every read is scoped to one project id; a trace id from another project is
simply absent.
"""

import time
from datetime import UTC, datetime

import structlog
from django.conf import settings

from tracer.services.clickhouse.v2 import trace_writer
from tracer.services.clickhouse.v2.adapter import CH_INSERT_COLUMNS
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TRAJECTORY_SPAN_COLUMNS,
    TrajectoryHydrationUnavailable,
    trajectory_read_state,
)

log = structlog.get_logger("ch25.collector_tombstones")

SPAN_COLUMNS = (*CH_INSERT_COLUMNS, "_version")
_IS_DELETED_AT = CH_INSERT_COLUMNS.index("is_deleted")
_UPDATED_AT_AT = CH_INSERT_COLUMNS.index("updated_at")
_READ_TIMEOUT_MS = 10_000
_READ_CHUNK = 500
# Typed JSON columns of ``spans`` (002_spans_v2.sql; 013 made
# ``attributes_extra`` a String). The native driver cannot decode the JSON
# type, so these are read as JSON text, the form the span writer inserts
# (``adapter._to_json_text``); other readers do the same (span_reader).
_JSON_COLUMNS = frozenset({"resource_attrs", "metadata"})


def clickhouse_reads_enabled() -> bool:
    return bool(getattr(settings, "CLICKHOUSE", {}).get("CH_ENABLED", False))


def _ids(trace_ids) -> tuple[str, ...]:
    return tuple(dict.fromkeys(str(t) for t in trace_ids if t))


def _pointer_columns() -> tuple[str, ...]:
    """The trajectory pointer columns a tombstone copies from its span.

    All six once they exist (READY or KILLED), so the tombstone version of an
    items_v1 span stays items_v1 with its envelope and item hashes instead of
    taking the column defaults (an inline row holding a preview). None while
    NOT_READY: the read and the insert are then unchanged. A read state that
    cannot be resolved does not block the delete; the tombstone is written
    without them, as before.
    """
    try:
        state = trajectory_read_state()
    except TrajectoryHydrationUnavailable as exc:
        log.warning("collector_trace_tombstones_without_pointers", error_code=exc.code)
        return ()
    return TRAJECTORY_SPAN_COLUMNS if state.projects_pointers else ()


def live_span_counts(
    project_id, trace_ids, *, server_execution_cap_ms: int | None = None
) -> dict[str, int]:
    """``{trace_id: live span count}`` for the project's traces in ClickHouse.

    Traces with no live span are omitted, so a trace id that never existed,
    that is already deleted, or that belongs to another project is absent.
    ``server_execution_cap_ms``, when given, is sent as the server's execution
    cap for this read; without it the read is sent as before.
    """
    ids = _ids(trace_ids)
    if not ids:
        return {}
    options = {}
    if server_execution_cap_ms is not None:
        options["server_execution_cap_ms"] = server_execution_cap_ms
    rows = (
        V2AnalyticsQueryService()
        .execute_ch_query(
            """
        SELECT trace_id, count() AS n_spans
        FROM (
            SELECT trace_id, id
            FROM spans
            PREWHERE project_id = %(project_id)s
            WHERE trace_id IN %(trace_ids)s
            GROUP BY project_id, trace_id, id
            HAVING argMax(is_deleted, _version) = 0
        )
        GROUP BY trace_id
        """,
            {"project_id": str(project_id), "trace_ids": ids},
            timeout_ms=_READ_TIMEOUT_MS,
            settings={"max_threads": 1},
            **options,
        )
        .data
    )
    return {str(row["trace_id"]): int(row["n_spans"]) for row in rows}


def tombstone_spans(project_id, trace_ids, *, limit: int, collect=None) -> int:
    """Write ``is_deleted=1`` rows for the project's live spans of these traces.

    Each page is two reads. The first groups by span and selects keys only
    (``trace_id``, ``id``, ``max(_version)``), keyset-paged on
    ``(trace_id, id)`` with ``LIMIT _READ_CHUNK``, so ClickHouse never builds
    a payload tuple for spans outside the page. The second fetches the full
    rows of exactly those ``(trace_id, id, _version)`` keys. The page's
    tombstones are inserted before the next page is read, so a trace of any
    size never sits in memory at once. ``limit`` bounds how many spans one
    call reads and writes in total. Raises when ClickHouse refuses a read or
    an insert, so the caller can retry; a repeated call is idempotent (the
    next version simply replaces the last, and spans already tombstoned are
    no longer live). Returns the number of tombstones written. ``collect``,
    a dict, receives ``{trace_id: {span ids}}`` of every span read (also of a
    page whose write failed), for what points at a span by id.
    """
    ids = _ids(trace_ids)
    if not ids:
        return 0
    pointers = _pointer_columns()
    after_trace, after_id = "", ""
    written = 0
    while written < limit:
        chunk = min(_READ_CHUNK, int(limit) - written)
        keys = _live_keys(project_id, ids, after_trace, after_id, chunk)
        if not keys:
            break
        if collect is not None:
            for key_trace, key_span, _version in keys:
                collect.setdefault(key_trace, set()).add(key_span)
        rows = _rows_for_keys(project_id, keys, pointers)
        now = datetime.now(UTC)
        batch = []
        for row in rows:
            values = list(row["span_row"])
            values[_IS_DELETED_AT] = 1
            values[_UPDATED_AT_AT] = now
            version = max(time.time_ns(), int(row["span_version"]) + 1)
            batch.append((*values, version))
        if batch:
            _insert(batch, pointers)
        written += len(batch)
        after_trace, after_id = keys[-1][0], keys[-1][1]
        if len(keys) < chunk:
            break
    log.info(
        "collector_trace_tombstones_written",
        project_id=str(project_id),
        n_traces=len(ids),
        n_spans=written,
    )
    return written


def _live_keys(project_id, ids, after_trace, after_id, chunk) -> list[tuple]:
    """One page of live span keys ``(trace_id, id, version)`` after the cursor.

    Selects no payload column: the GROUP BY only aggregates the version and
    the deleted flag, so its cost does not grow with span size.
    """
    rows = (
        V2AnalyticsQueryService()
        .execute_ch_query(
            """
        SELECT trace_id, id, max(_version) AS span_version
        FROM spans
        PREWHERE project_id = %(project_id)s
        WHERE trace_id IN %(trace_ids)s
          AND (trace_id, id) > (%(after_trace)s, %(after_id)s)
        GROUP BY project_id, trace_id, id
        HAVING argMax(is_deleted, _version) = 0
        ORDER BY trace_id, id
        LIMIT %(limit)s
        """,
            {
                "project_id": str(project_id),
                "trace_ids": ids,
                "after_trace": after_trace,
                "after_id": after_id,
                "limit": chunk,
            },
            timeout_ms=_READ_TIMEOUT_MS,
            settings={"max_threads": 1},
        )
        .data
    )
    return [
        (str(row["trace_id"]), str(row["id"]), int(row["span_version"])) for row in rows
    ]


def _rows_for_keys(
    project_id, keys: list[tuple], pointers: tuple[str, ...] = ()
) -> list[dict]:
    """The full rows of exactly these ``(trace_id, id, _version)`` keys.

    No grouping: the key tuple picks the newest version of each span. Exact
    duplicates (unmerged parts with the same version) collapse to one row.
    ``pointers`` follow ``CH_INSERT_COLUMNS`` in each row's tuple.
    """
    columns = ", ".join(
        f"toJSONString({name})" if name in _JSON_COLUMNS else name
        for name in (*CH_INSERT_COLUMNS, *pointers)
    )
    return list(
        V2AnalyticsQueryService()
        .execute_ch_query(
            f"""
        SELECT tuple({columns}) AS span_row, _version AS span_version
        FROM spans
        PREWHERE project_id = %(project_id)s
        WHERE trace_id IN %(trace_ids)s
          AND (trace_id, id, _version) IN %(keys)s
        LIMIT 1 BY trace_id, id
        """,
            {
                "project_id": str(project_id),
                "trace_ids": tuple(dict.fromkeys(k[0] for k in keys)),
                "keys": tuple(keys),
            },
            timeout_ms=_READ_TIMEOUT_MS,
            settings={"max_threads": 1},
        )
        .data
        or []
    )


def _insert(batch: list, pointers: tuple[str, ...] = ()) -> None:
    try:
        trace_writer.insert_rows(
            "spans", batch, [*CH_INSERT_COLUMNS, *pointers, "_version"]
        )
    except Exception:
        trace_writer._reset_client()
        raise
