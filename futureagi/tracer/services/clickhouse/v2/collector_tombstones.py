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
import uuid
from datetime import UTC, datetime

import structlog
from django.conf import settings

from tracer.services.clickhouse.query_builders.base import NIL_UUID
from tracer.services.clickhouse.v2 import trace_writer
from tracer.services.clickhouse.v2.adapter import (
    CH_INSERT_COLUMNS,
    split_by_partition_day,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

log = structlog.get_logger("ch25.collector_tombstones")

SPAN_COLUMNS = (*CH_INSERT_COLUMNS, "_version")
_IS_DELETED_AT = CH_INSERT_COLUMNS.index("is_deleted")
_UPDATED_AT_AT = CH_INSERT_COLUMNS.index("updated_at")
_TRACE_ID_AT = CH_INSERT_COLUMNS.index("trace_id")
_ID_AT = CH_INSERT_COLUMNS.index("id")
_READ_TIMEOUT_MS = 10_000
_READ_CHUNK = 500
# Span keys of one read (ids and versions only, no content): the most spans one
# delete request may touch by default, so such a delete reads its keys once.
_KEY_READ_CHUNK = 50_000
# Typed JSON columns of ``spans`` (002_spans_v2.sql; 013 made
# ``attributes_extra`` a String). The native driver cannot decode the JSON
# type, so these are read as JSON text, the form the span writer inserts
# (``adapter._to_json_text``); other readers do the same (span_reader).
_JSON_COLUMNS = frozenset({"resource_attrs", "metadata"})
# Columns of a ``traces`` row that its tombstone leaves at their defaults.
_TRACE_CONTENT_COLUMNS = frozenset({"metadata", "input", "output", "error"})
# A span's live identity: the table sort key with the exact start_time, which
# is how the trace-detail and trace-root readers group a span. One span id can
# have several (a collector row and a mirror, or a move the mirror could not
# retire). ``live_span_counts`` and ``_live_keys`` both group by it, so the
# delete's cap check and expected count use the unit ``tombstone_spans``
# counts: span ids with at least one live identity.
_LIVE_IDENTITY = "project_id, observation_type, service_name, start_time, trace_id, id"


def clickhouse_reads_enabled() -> bool:
    return bool(getattr(settings, "CLICKHOUSE", {}).get("CH_ENABLED", False))


def _ids(trace_ids) -> tuple[str, ...]:
    return tuple(dict.fromkeys(str(t) for t in trace_ids if t))


def live_span_counts(
    project_id, trace_ids, *, server_execution_cap_ms: int | None = None
) -> dict[str, int]:
    """``{trace_id: live span count}`` for the project's traces in ClickHouse.

    A span counts once when any of its identities (``_LIVE_IDENTITY``) is
    live, the unit ``tombstone_spans`` reads, counts and caps. Traces with no
    live span are omitted, so a trace id that never existed, that is already
    deleted, or that belongs to another project is absent.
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
            f"""
        SELECT trace_id, uniqExact(id) AS n_spans
        FROM (
            SELECT trace_id, id
            FROM spans
            PREWHERE project_id = %(project_id)s
            WHERE trace_id IN %(trace_ids)s
            GROUP BY {_LIVE_IDENTITY}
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


def session_ids_of_traces(project_id, trace_ids) -> list[str]:
    """The sessions the project's spans of these traces ever carried, sorted.

    Deleted spans count: a tombstone is a copy of its span, so the answer is
    the same before and after a delete, and a retried cascade reads it again.
    So does every version of a span: one that moved to another session was
    read as part of both.
    """
    ids = _ids(trace_ids)
    if not ids:
        return []
    rows = (
        V2AnalyticsQueryService()
        .execute_ch_query(
            """
        SELECT DISTINCT toString(trace_session_id) AS session_id
        FROM spans
        PREWHERE project_id = %(project_id)s
        WHERE trace_id IN %(trace_ids)s
          AND trace_session_id IS NOT NULL
          AND trace_session_id != toUUID(%(no_session)s)
        """,
            {
                "project_id": str(project_id),
                "trace_ids": ids,
                "no_session": NIL_UUID,
            },
            timeout_ms=_READ_TIMEOUT_MS,
            settings={"max_threads": 1},
            server_execution_cap_ms=_READ_TIMEOUT_MS,
        )
        .data
    )
    return sorted(str(row["session_id"]) for row in rows)


def deleted_traces_of_sessions(
    project_id, session_ids, *, after: str = "", limit: int
) -> list[str]:
    """Up to ``limit`` ids, in order from ``after``, of the project's traces
    that were part of these sessions and hold no live span any more.

    A tombstone is a copy of its span, so the answer keeps naming a trace
    whose delete got no further than its tombstones. A trace with any live
    span is left out: it was sent again, or it is part of another session.
    A span belongs to the session its newest version carries.
    """
    ids = _ids(session_ids)
    if not ids:
        return []
    rows = (
        V2AnalyticsQueryService()
        .execute_ch_query(
            f"""
        SELECT trace_id
        FROM (
            SELECT trace_id,
                   argMax(tuple(is_deleted, trace_session_id), _version) AS latest
            FROM spans
            PREWHERE project_id = %(project_id)s
            WHERE trace_id > %(after)s
              AND trace_id IN (
                SELECT DISTINCT trace_id
                FROM spans
                PREWHERE project_id = %(project_id)s
                WHERE trace_session_id IN %(session_ids)s
              )
            GROUP BY {_LIVE_IDENTITY}
        )
        GROUP BY trace_id
        HAVING countIf(latest.1 = 0) = 0
           AND countIf(latest.2 IN %(session_ids)s) > 0
        ORDER BY trace_id
        LIMIT %(limit)s
        """,
            {
                "project_id": str(project_id),
                "session_ids": ids,
                "after": str(after),
                "limit": int(limit),
            },
            timeout_ms=_READ_TIMEOUT_MS,
            settings={"max_threads": 1},
            server_execution_cap_ms=_READ_TIMEOUT_MS,
        )
        .data
    )
    return [str(row["trace_id"]) for row in rows]


def span_counts(
    project_id, *, trace_ids=(), session_ids=()
) -> dict[str, tuple[int, int]]:
    """``{id: (spans, live spans)}`` of these traces, or of these sessions, in
    one read; an id ClickHouse holds no span of is absent. A span belongs to
    the session its newest version carries."""
    traces, sessions = _ids(trace_ids), _ids(session_ids)
    if not traces and not sessions:
        return {}
    params: dict = {"project_id": str(project_id)}
    if sessions:
        params["session_ids"] = sessions
        of_traces = """(
                SELECT DISTINCT trace_id
                FROM spans
                PREWHERE project_id = %(project_id)s
                WHERE trace_session_id IN %(session_ids)s
            )"""
        unit, of_unit = "toString(latest.2)", "WHERE latest.2 IN %(session_ids)s"
    else:
        params["trace_ids"] = traces
        of_traces, unit, of_unit = "%(trace_ids)s", "trace_id", ""
    rows = (
        V2AnalyticsQueryService()
        .execute_ch_query(
            f"""
        SELECT {unit} AS unit_id, count() AS n_spans, countIf(latest.1 = 0) AS n_live
        FROM (
            SELECT trace_id,
                   argMax(tuple(is_deleted, trace_session_id), _version) AS latest
            FROM spans
            PREWHERE project_id = %(project_id)s
            WHERE trace_id IN {of_traces}
            GROUP BY {_LIVE_IDENTITY}
        )
        {of_unit}
        GROUP BY unit_id
        """,
            params,
            timeout_ms=_READ_TIMEOUT_MS,
            settings={"max_threads": 1},
            server_execution_cap_ms=_READ_TIMEOUT_MS,
        )
        .data
    )
    return {
        str(row["unit_id"]): (int(row["n_spans"]), int(row["n_live"])) for row in rows
    }


def every_span_deleted(counts) -> bool:
    """Whether a unit whose ids have these ``span_counts`` was deleted.

    False when there are none: retention drops a span's rows with its text and
    leaves no tombstone, so a unit that aged out is not one a person deleted.
    """
    counts = list(counts)
    return bool(counts) and not any(live for _, live in counts)


def deleted_trace_ids(
    project_id, trace_ids, *, observation_type: str, service_name: str
) -> set[str]:
    """The ids among ``trace_ids`` whose spans of one producer are all deleted.

    For a producer that sends the same trace id again and again (a voice call
    pulled on every poll): a tombstone and no live identity means the trace was
    deleted here, while an id never stored, or stored again since, is absent.
    ``observation_type`` and ``service_name`` name the producer's spans. They
    follow ``project_id`` in the sort key, so the read touches only its rows,
    not the project's other spans. Raises what the read raises.
    """
    ids = _ids(trace_ids)
    if not ids:
        return set()
    rows = (
        V2AnalyticsQueryService()
        .execute_ch_query(
            f"""
        SELECT trace_id
        FROM (
            SELECT trace_id, argMax(is_deleted, _version) AS latest_is_deleted
            FROM spans
            PREWHERE project_id = %(project_id)s
                 AND observation_type = %(observation_type)s
                 AND service_name = %(service_name)s
            WHERE trace_id IN %(trace_ids)s
            GROUP BY {_LIVE_IDENTITY}
        )
        GROUP BY trace_id
        HAVING min(latest_is_deleted) = 1
        """,
            {
                "project_id": str(project_id),
                "observation_type": observation_type,
                "service_name": service_name,
                "trace_ids": ids,
            },
            timeout_ms=_READ_TIMEOUT_MS,
            settings={"max_threads": 1},
            server_execution_cap_ms=_READ_TIMEOUT_MS,
        )
        .data
    )
    return {str(row["trace_id"]) for row in rows or []}


def tombstone_trace_rows(project_id, trace_ids, *, written_before=None) -> int:
    """Write an ``is_deleted=1`` row to ``traces`` for each of these traces.

    ``spans`` tombstones hide a trace from the lists, which read spans. What
    reads ``traces`` itself (the SQL workbench relation, tag suggestions) goes
    by that table's own ``is_deleted``. The latest live row is read and
    inserted again with a newer ``_version``. ``created_at`` is kept: it is
    the partition key, so the pair stays in one partition. The trace's content
    (``_TRACE_CONTENT_COLUMNS``) is neither read nor repeated.

    ``written_before`` (the deletion time) leaves a row written after it
    alone, so a retry never hides a trace that was sent again. A trace with no
    live row is skipped, which makes a repeated call harmless. Raises when
    ClickHouse refuses the read or the insert. Returns the rows written.
    """
    ids = [trace_id for trace_id in _ids(trace_ids) if _is_uuid(trace_id)]
    columns = [
        name
        for name in trace_writer._TRACE_COLUMNS
        if name not in _TRACE_CONTENT_COLUMNS
    ]
    column_list = ", ".join(columns)
    deleted_at = columns.index("is_deleted")
    updated_at = columns.index("updated_at")
    version_at = columns.index("_version")
    having = "argMax(is_deleted, _version) = 0"
    params: dict[str, object] = {"project_id": str(project_id)}
    if written_before is not None:
        having += " AND max(_version) <= %(written_before)s"
        params["written_before"] = int(written_before.timestamp() * 1_000_000) * 1000
    written = 0
    for start in range(0, len(ids), _READ_CHUNK):
        rows = (
            V2AnalyticsQueryService()
            .execute_ch_query(
                f"""
        SELECT argMax(tuple({column_list}), _version) AS trace_row
        FROM traces
        PREWHERE project_id = %(project_id)s
          AND id IN %(trace_ids)s
        GROUP BY project_id, id
        HAVING {having}
        """,
                {**params, "trace_ids": tuple(ids[start : start + _READ_CHUNK])},
                timeout_ms=_READ_TIMEOUT_MS,
                settings={"max_threads": 1},
                server_execution_cap_ms=_READ_TIMEOUT_MS,
            )
            .data
        )
        now = datetime.now(UTC)
        batch = []
        for row in rows or []:
            values = list(row["trace_row"])
            values[deleted_at] = 1
            values[updated_at] = now
            values[version_at] = max(time.time_ns(), int(values[version_at]) + 1)
            batch.append(values)
        if not batch:
            continue
        try:
            trace_writer.insert_rows("traces", batch, columns)
        except Exception:
            trace_writer._reset_client()
            raise
        written += len(batch)
    return written


def _is_uuid(value: str) -> bool:
    """``traces.id`` is a UUID; any other trace id has no row there."""
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def tombstone_spans(project_id, trace_ids, *, limit: int, collect=None) -> int:
    """Write ``is_deleted=1`` rows for the project's live spans of these traces.

    The keys are read first, ``_KEY_READ_CHUNK`` at a time, which is one read
    for any delete made through the API: per span id (``trace_id``, ``id``)
    the newest ``_version`` of each of its live identities
    (``_LIVE_IDENTITY``), keyset-paged on ``(trace_id, id)``. That read goes
    over the project's rows whatever its limit is, so it is not repeated per
    page of rows. Then, a page of ``_READ_CHUNK`` keys at a time, the full
    rows of exactly those ``(trace_id, id, _version)`` keys are fetched, so
    ClickHouse never builds a payload tuple for spans outside the page. A span
    id written under two identities (a collector row and a mirror that differ
    in type, service or start_time) gets a tombstone at each, so no identity
    stays live. The page's tombstones are written before the next page's rows
    are read, so the content of a trace of any size never sits in memory at
    once. A span whose row was replaced and merged away since the keys were
    read is not counted, so the caller sees the shortfall and asks again.
    They are one insert per block of at
    most ``MAX_PARTITION_DAYS_PER_INSERT`` ``start_time`` days (one insert
    for most pages), since ClickHouse refuses a block that touches more
    daily partitions; a block holding two rows of one span id is sent with
    insert-time dedup off, which would otherwise keep one row per sort key.
    ``limit`` bounds how many spans (ids, not identities) one call reads and
    writes in total. Raises when ClickHouse refuses a read or an insert, so
    the caller can retry; a repeated call is idempotent (the next version
    simply replaces the last, and spans already tombstoned are no longer
    live). Returns the number of spans tombstoned, in the unit of
    ``live_span_counts``. ``collect``, a dict, receives
    ``{trace_id: {span ids}}`` of every span read (also of a page whose write
    failed), for what points at a span by id.
    """
    ids = _ids(trace_ids)
    if not ids:
        return 0
    after_trace, after_id = "", ""
    written = 0
    while written < limit:
        key_limit = min(_KEY_READ_CHUNK, int(limit) - written)
        keys = _live_keys(project_id, ids, after_trace, after_id, key_limit)
        if not keys:
            break
        for start in range(0, len(keys), _READ_CHUNK):
            page = keys[start : start + _READ_CHUNK]
            if collect is not None:
                for key_trace, key_span, _versions in page:
                    collect.setdefault(key_trace, set()).add(key_span)
            written += _tombstone_page(project_id, page)
        after_trace, after_id = keys[-1][0], keys[-1][1]
        if len(keys) < key_limit:
            break
    log.info(
        "collector_trace_tombstones_written",
        project_id=str(project_id),
        n_traces=len(ids),
        n_spans=written,
    )
    return written


def _tombstone_page(project_id, keys: list[tuple]) -> int:
    """Write the tombstones of one page of ``_live_keys``; the spans written."""
    now = datetime.now(UTC)
    batch = []
    spans = set()
    for row in _rows_for_keys(project_id, keys):
        values = list(row["span_row"])
        values[_IS_DELETED_AT] = 1
        values[_UPDATED_AT_AT] = now
        version = max(time.time_ns(), int(row["span_version"]) + 1)
        batch.append((*values, version))
        spans.add(_span_key(values))
    # A page of spans spread over many days is cut into blocks of at most
    # MAX_PARTITION_DAYS_PER_INSERT days; one of fewer days stays one insert.
    for block in split_by_partition_day(batch):
        # Two rows of one span id can share a sort key (identities inside one
        # hour, so one block); only such a block needs the dedup off.
        shared_keys = len(block) > len({_span_key(values) for values in block})
        _insert(block, settings=trace_writer.NO_INSERT_DEDUP if shared_keys else None)
    # Spans, not rows: callers compare this with ``live_span_counts``.
    return len(spans)


def _span_key(values) -> tuple[str, str]:
    """``(trace_id, id)`` of a ``spans`` row in insert column order."""
    return str(values[_TRACE_ID_AT]), str(values[_ID_AT])


def _live_keys(project_id, ids, after_trace, after_id, chunk) -> list[tuple]:
    """One page of live spans ``(trace_id, id, versions)`` after the cursor.

    ``versions`` holds the newest ``_version`` of each live identity
    (``_LIVE_IDENTITY``) of the span id, the grouping ``live_span_counts``
    uses. Paged per span id, so a page never splits one id's identities and
    the cursor skips none. Selects no payload column, so its cost does not
    grow with span size.
    """
    rows = (
        V2AnalyticsQueryService()
        .execute_ch_query(
            f"""
        SELECT trace_id, id, groupArray(identity_version) AS span_versions
        FROM (
            SELECT trace_id, id, max(_version) AS identity_version
            FROM spans
            PREWHERE project_id = %(project_id)s
            WHERE trace_id IN %(trace_ids)s
              AND (trace_id, id) > (%(after_trace)s, %(after_id)s)
            GROUP BY {_LIVE_IDENTITY}
            HAVING argMax(is_deleted, _version) = 0
        )
        GROUP BY trace_id, id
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
        (
            str(row["trace_id"]),
            str(row["id"]),
            tuple(sorted(int(version) for version in row["span_versions"])),
        )
        for row in rows
    ]


def _rows_for_keys(project_id, keys: list[tuple]) -> list[dict]:
    """The full rows of these spans at each of their identities' versions.

    ``keys`` are ``_live_keys`` pages; each ``(trace_id, id, _version)`` is
    matched, so every live identity of a span id is read. No grouping: the
    key tuple picks the newest version of each identity. Exact duplicates
    (unmerged parts with the same version) collapse to one row per identity.
    """
    versions = tuple(
        (trace_id, span_id, version)
        for trace_id, span_id, span_versions in keys
        for version in span_versions
    )
    columns = ", ".join(
        f"toJSONString({name})" if name in _JSON_COLUMNS else name
        for name in CH_INSERT_COLUMNS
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
        LIMIT 1 BY trace_id, id, observation_type, service_name, start_time,
                   _version
        """,
            {
                "project_id": str(project_id),
                "trace_ids": tuple(dict.fromkeys(k[0] for k in keys)),
                "keys": versions,
            },
            timeout_ms=_READ_TIMEOUT_MS,
            settings={"max_threads": 1},
        )
        .data
        or []
    )


def _insert(batch: list, *, settings=None) -> None:
    try:
        if settings is None:
            trace_writer.insert_rows("spans", batch, list(SPAN_COLUMNS))
        else:
            trace_writer.insert_rows(
                "spans", batch, list(SPAN_COLUMNS), settings=settings
            )
    except Exception:
        trace_writer._reset_client()
        raise
