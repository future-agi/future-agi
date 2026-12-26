"""ClickHouse-backed lookups that previously hit the dropped GIN indexes
(``tracer_obse_span_at_gin`` on ``span_attributes`` and
``tracer_obse_eval_attr_gin`` on ``eval_attributes``).

These helpers exist so the small number of callers that needed JSONB
key-existence / containment lookups don't fall back to a sequential scan
on the 656 GB ``tracer_observation_span`` table now that the GINs are gone.

Each helper degrades gracefully: if ClickHouse is disabled / unavailable
it returns the same shape an empty result would, with an info-level log,
so callers can keep working (though potentially with degraded results
until CH is restored). The simulator lookup and the attribute lookups of one
trace or of a trace set raise a failed read instead of answering it with an
empty result.

Notes on the schema (the v2 ``spans`` table):
  - ``attrs_string``/``attrs_number``/``attrs_bool`` are Map columns
    holding the span attributes by value type. ``mapContains(...)`` over
    these maps is the cheapest way to test key existence. Trajectory
    compaction never changes them.
  - ``attributes_extra`` is a String column with the JSON of every other
    attribute (null, array and object values among them). On a compacted
    (``items_v1``) row it lacks the promoted content attributes and holds
    sentinel keys, so SQL here reads only a fixed key that is neither.
  - ``spans`` is a ReplacingMergeTree: the newest version (``_version``)
    of a span decides its attributes and whether it is deleted
    (``is_deleted``); older versions stay readable until a merge.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

import structlog

from tracer.services.clickhouse.client import (
    ClickHouseClient,
    get_clickhouse_client,
    is_clickhouse_enabled,
)
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.v2.trajectory_sql import PROMOTED_KEYS
from tracer.services.user_attribute_contract import (
    UNSUPPORTED_USER_ATTRIBUTE_PREFIXES,
)
from tracer.utils.skill_files_read import reserved_value_key, stored_file_attributes

logger = structlog.get_logger(__name__)

_READ_TIMEOUT_MS = 9_500
_READ_MAX_BYTES = 36 * 1024 * 1024 * 1024
_READ_MAX_RESULT_BYTES = 64 * 1024 * 1024
_READ_MAX_RESULT_ROWS = 100_000
_READ_SETTINGS = {
    "max_threads": 1,
    "read_overflow_mode": "throw",
    "max_bytes_to_read": _READ_MAX_BYTES,
    "max_memory_usage": _READ_MAX_BYTES,
    "max_result_bytes": _READ_MAX_RESULT_BYTES,
    "result_overflow_mode": "throw",
    "timeout_overflow_mode": "throw",
    # A trace set is rendered into the statement (about 40 bytes an id, up to
    # three times), past the server's 256 KiB default for a large cluster.
    "max_query_size": 16 * 1024 * 1024,
}

# The ORDER BY of ``spans``: the rows a ReplacingMergeTree merge collapses into
# one span, so grouping by it and taking argMax(..., _version) reads each
# span's newest version.
_SPAN_VERSION_KEY = (
    "project_id, observation_type, service_name, toStartOfHour(start_time), "
    "trace_id, id"
)
# Trace ids bound into one statement of the batched simulator lookup:
# parameters are inlined, about 40 bytes a UUID.
_TRACE_ID_BATCH = 2_500
_SIMULATOR_CALL_KEY = "fi.simulator.call_execution_id"
# Stable error code of a failed trace attribute read, for logs and callers.
TRACE_ATTRIBUTES_READ_FAILED = "trace_attributes_read_failed"


def _read_settings(*, max_result_rows: int) -> dict[str, int | str]:
    """Return the finite result envelope for one attribute lookup read."""

    if max_result_rows <= 0:
        raise ValueError("max_result_rows must be positive")
    return {
        **_READ_SETTINGS,
        "max_result_rows": min(int(max_result_rows), _READ_MAX_RESULT_ROWS),
    }


@dataclass(frozen=True)
class AttributeKey:
    """One distinct span attribute key discovered for a project."""

    key: str
    type: str  # "string" | "number" | "boolean"
    count: int


@dataclass(frozen=True)
class TraceAttribute:
    """One attribute key with the distinct values it took across a trace's
    spans. If only one value appears, ``values`` has length 1; cross-span
    conflicts surface as length>1 and the caller can render ``[varies]``.
    """

    key: str
    type: str  # "string" | "number" | "boolean"
    values: list[str]  # stringified for transport — caller may coerce on type


class TraceAttributesUnavailable(RuntimeError):
    """A read of the attributes of one trace, or of a set of traces, failed:
    they are unknown, which is not the same as traces that carry none.
    ``code`` is a stable error code for logs and callers."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _ch_available() -> bool:
    if not is_clickhouse_enabled():
        return False
    client = get_clickhouse_client()
    return client is not None and client.is_configured


def list_attribute_keys_for_project(project_id: str) -> list[AttributeKey]:
    """Return every distinct span attribute key seen for the project.

    Walks the three shredded Map columns on the ``spans`` table
    (``attrs_string`` / ``attrs_number`` / ``attrs_bool``) and reports
    each key with its inferred type and total occurrence count, sorted by
    occurrences descending.

    Returns an empty list (with a log) if ClickHouse is unavailable.
    """
    if not project_id:
        return []
    if not is_clickhouse_enabled():
        logger.info(
            "ch_unavailable_for_attribute_keys_lookup",
            project_id=project_id,
        )
        return []

    analytics = AnalyticsQueryService()
    result = analytics.get_span_attribute_keys_ch_for_projects(
        [project_id],
        include_counts=True,
        order_by_count_desc=True,
    )

    logger.info(
        "span_attribute_keys_fetched",
        project_id=project_id,
        key_count=len(result),
    )

    return [
        AttributeKey(
            key=row["key"],
            type=row["type"],
            count=row["count"],
        )
        for row in result
    ]


def _served_values(key: str, values: Iterable[str]) -> list[str]:
    """The distinct values of ``key`` that may be served, each as text.

    Each value is cleaned as every other span read path cleans a stored
    attribute: a skill file-read evidence key serves nothing, and a ``fi`` or
    ``fi.skill`` container keeps only what is free of that evidence."""
    served: list[str] = []
    for value in values:
        kept = stored_file_attributes({key: value})
        if key not in kept:
            continue
        clean = kept[key]
        text = clean if isinstance(clean, str) else json.dumps(clean, sort_keys=True)
        if text not in served:
            served.append(text)
    return served


def _require_project(project_id: str | None) -> str:
    """The project a trace-keyed read is pinned to; raises when there is none.

    Trace ids are only unique within a project: two projects can hold spans
    under the same trace id, so a read keyed on trace id alone answers with
    both projects' rows. Raise instead of reading without the project.
    """
    if not project_id or not str(project_id).strip():
        raise ValueError("project_id is required for a trace-keyed read")
    return str(project_id)


def list_attributes_for_trace(project_id: str, trace_id: str) -> list[TraceAttribute]:
    """Return distinct (key, type, values[]) per attribute on a single trace.

    Walks the three shredded Map columns (``attrs_string`` /
    ``attrs_number`` / ``attrs_bool``) for every span of the trace in
    ``project_id``, groups by key, and emits one row per key with the
    distinct value set seen across that trace's spans. A trace with
    consistent attribute values renders cleanly; cross-span drift (e.g. a
    flag toggled mid-trace) surfaces as ``values=["a", "b"]``.
    Each span is read at its newest version, and a span whose newest
    version is deleted contributes nothing.

    ``project_id`` is required (``ValueError`` without it): the same trace id
    can exist in another project, and only the project pin keeps that
    project's spans out.

    Only the spans ``project_id`` holds are read: the same trace id can be
    held by another project. A missing trace reads nothing.

    Returns an empty list (with a log) if ClickHouse is disabled. A failed
    read is logged at error level and raises ``TraceAttributesUnavailable``
    (code ``TRACE_ATTRIBUTES_READ_FAILED``): the attributes are unknown, not
    empty. A trajectory refusal keeps its own type.

    Skill file-read evidence is never returned: its keys are left out, and a
    ``fi`` or ``fi.skill`` container value is returned without it.
    """
    pid = _require_project(project_id)
    if not trace_id:
        return []
    if not is_clickhouse_enabled():
        logger.info(
            "ch_unavailable_for_trace_attributes_lookup",
            trace_id=trace_id,
        )
        return []

    # ``latest`` holds one row per span with its newest version's maps.
    # arrayZip(mapKeys, mapValues) flattened by ARRAY JOIN then gives one
    # row per (span, key, value) tuple. The CTE unions the three typed
    # Maps so we can group by key once across all of them.
    query = f"""
        WITH latest AS (
            SELECT
                argMax(attrs_string, _version) AS latest_string,
                argMax(attrs_number, _version) AS latest_number,
                argMax(attrs_bool, _version) AS latest_bool,
                argMax(is_deleted, _version) AS latest_deleted
            FROM spans
            WHERE project_id = %(pid)s AND trace_id = %(trace_id)s
            GROUP BY {_SPAN_VERSION_KEY}
        ),
        attrs AS (
            SELECT pair.1 AS attr_key, toString(pair.2) AS attr_value,
                   'string' AS attr_type
            FROM latest
            ARRAY JOIN arrayZip(
                mapKeys(latest_string), mapValues(latest_string)
            ) AS pair
            WHERE latest_deleted = 0

            UNION ALL

            SELECT pair.1 AS attr_key, toString(pair.2) AS attr_value,
                   'number' AS attr_type
            FROM latest
            ARRAY JOIN arrayZip(
                mapKeys(latest_number), mapValues(latest_number)
            ) AS pair
            WHERE latest_deleted = 0

            UNION ALL

            SELECT pair.1 AS attr_key, toString(pair.2) AS attr_value,
                   'boolean' AS attr_type
            FROM latest
            ARRAY JOIN arrayZip(
                mapKeys(latest_bool), mapValues(latest_bool)
            ) AS pair
            WHERE latest_deleted = 0
        )
        SELECT attr_key, any(attr_type), groupUniqArray(attr_value)
        FROM attrs
        GROUP BY attr_key
        ORDER BY attr_key
    """
    params = {"pid": pid, "trace_id": str(trace_id)}
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryContentUnavailable,
        TrajectoryHydrationUnavailable,
    )

    try:
        client = ClickHouseClient()
        rows, _column_types, query_time_ms = client.execute_read(
            query,
            params,
            timeout_ms=_READ_TIMEOUT_MS,
            settings=_read_settings(max_result_rows=_READ_MAX_RESULT_ROWS),
        )
    except (TrajectoryContentUnavailable, TrajectoryHydrationUnavailable):
        # A trajectory refusal reaches the caller as itself, never as a
        # failed attribute read.
        raise
    except Exception as e:
        logger.error(
            "ch_trace_attributes_lookup_failed",
            error_code=TRACE_ATTRIBUTES_READ_FAILED,
            error_class=type(e).__name__,
            error=str(e),
            project_id=project_id,
            trace_id=trace_id,
        )
        raise TraceAttributesUnavailable(TRACE_ATTRIBUTES_READ_FAILED) from e

    logger.info(
        "trace_attributes_fetched",
        trace_id=trace_id,
        attribute_count=len(rows),
        query_time_ms=query_time_ms,
    )

    attributes: list[TraceAttribute] = []
    for row in rows:
        served = _served_values(row[0], row[2])
        if served:
            attributes.append(TraceAttribute(key=row[0], type=row[1], values=served))
    return attributes


def list_attribute_keys_for_traces(
    project_id: str, trace_ids: Iterable[str]
) -> list[AttributeKey]:
    """Distinct attribute keys across a set of traces (batched, one CH query).

    Returns [{key, type, count}] where count = number of traces carrying
    that key.  Replaces the per-trace loop in the RCA agent's
    list(attribute_keys) handler. ``ValueError`` without a project,
    ``TraceAttributesUnavailable`` when the read fails.
    """
    pid = _require_project(project_id)
    ids = [str(t) for t in trace_ids if t]
    if not ids or not is_clickhouse_enabled():
        return []

    query = """
        WITH attrs AS (
            SELECT toString(trace_id) AS tid,
                   key, 'string' AS type
            FROM spans
            ARRAY JOIN mapKeys(attrs_string) AS key
            WHERE project_id = %(pid)s AND is_deleted = 0
              AND trace_id IN %(tids)s

            UNION ALL

            SELECT toString(trace_id) AS tid,
                   key, 'number' AS type
            FROM spans
            ARRAY JOIN mapKeys(attrs_number) AS key
            WHERE project_id = %(pid)s AND is_deleted = 0
              AND trace_id IN %(tids)s

            UNION ALL

            SELECT toString(trace_id) AS tid,
                   key, 'boolean' AS type
            FROM spans
            ARRAY JOIN mapKeys(attrs_bool) AS key
            WHERE project_id = %(pid)s AND is_deleted = 0
              AND trace_id IN %(tids)s
        )
        SELECT key, any(type) AS type, uniqExact(tid) AS trace_count
        FROM attrs
        GROUP BY key
        ORDER BY trace_count DESC
    """
    params = {"pid": pid, "tids": ids}

    try:
        client = ClickHouseClient()
        rows, _types, query_time_ms = client.execute_read(
            query,
            params,
            timeout_ms=_READ_TIMEOUT_MS,
            settings=_read_settings(max_result_rows=_READ_MAX_RESULT_ROWS),
        )
    except Exception as e:
        logger.warning(
            "ch_batch_attribute_keys_failed",
            error=str(e),
            trace_count=len(ids),
        )
        raise TraceAttributesUnavailable(TRACE_ATTRIBUTES_READ_FAILED) from e

    logger.info(
        "batch_attribute_keys_fetched",
        trace_count=len(ids),
        key_count=len(rows),
        query_time_ms=query_time_ms,
    )
    return [AttributeKey(key=r[0], type=r[1], count=r[2]) for r in rows]


@dataclass(frozen=True)
class AttributeBucket:
    """One value of an attribute key with its occurrence count across a
    trace set — the count is span occurrences or distinct traces depending
    on the caller's request."""

    value: str
    count: int


def scoped_trace_ids(
    project_id: str,
    trace_ids: Iterable[str],
    filters: list[dict],
) -> list[str] | None:
    """Narrow a trace-id set by canonical filters, evaluated in ClickHouse.

    The blast-radius pattern: callers pass the cluster's stored trace_ids
    (`trace_ids`); this returns the subset whose spans satisfy `filters`
    (attr.* / eval.* / annotation / column), evaluated via the prod-proven
    ClickHouseFilterBuilder against the shredded `spans` table.

    `filters` is the canonical FE/BE contract (list of
    {column_id, filter_config{col_type, filter_type, filter_op, filter_value}}).

    Returns the surviving trace-id list, or None when CH is unavailable
    (caller decides whether to fall back to the unfiltered set or error).
    ``ValueError`` without a project.
    """
    pid = _require_project(project_id)
    ids = [str(t) for t in trace_ids if t]
    if not ids:
        return []
    if not filters:
        return ids
    if not is_clickhouse_enabled():
        logger.info("ch_unavailable_for_scoped_trace_ids", project_id=project_id)
        return None

    # Imported lazily — heavy module, only needed when filters are present.
    from tracer.services.clickhouse.query_builders.filters import (
        ClickHouseFilterBuilder,
    )

    fb = ClickHouseFilterBuilder(
        table="spans",
        query_mode=ClickHouseFilterBuilder.QUERY_MODE_SPAN,
        project_id=pid,
        score_date_scope=False,
    )
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
    )

    try:
        where, params = fb.translate(filters)
    except TrajectoryHydrationUnavailable as exc:
        # A content filter this compiler cannot answer exactly in a compacted
        # scope: unavailable (the caller reports it), never the unfiltered set.
        logger.warning(
            "ch_scoped_trace_ids_content_filter_unavailable",
            error_code=exc.code,
            project_id=project_id,
        )
        return None
    params = dict(params)
    params["_pid"] = pid
    params["_tids"] = ids

    where_clause = f" AND ({where})" if where else ""
    query = (
        "SELECT DISTINCT toString(trace_id) FROM spans "
        "WHERE project_id = %(_pid)s "
        "AND is_deleted = 0 "
        "AND trace_id IN %(_tids)s"
        f"{where_clause}"
    )
    try:
        client = ClickHouseClient()
        rows, _types, query_time_ms = client.execute_read(
            query,
            params,
            timeout_ms=_READ_TIMEOUT_MS,
            settings=_read_settings(max_result_rows=max(1, len(ids))),
        )
    except Exception as e:
        logger.warning(
            "ch_scoped_trace_ids_failed",
            error=str(e),
            project_id=project_id,
        )
        return None

    logger.info(
        "scoped_trace_ids_fetched",
        project_id=project_id,
        in_count=len(ids),
        out_count=len(rows),
        query_time_ms=query_time_ms,
    )
    return [row[0] for row in rows]


def aggregate_attribute_over_traces(
    project_id: str,
    trace_ids: Iterable[str],
    attr_key: str,
    distinct_traces: bool = True,
) -> list[AttributeBucket]:
    """Value distribution of one attribute key across a set of traces.

    The killer cluster-RCA primitive: "of the failing traces, how do they
    split across attr.<key>?". Walks the three shredded Map columns,
    extracts the value of `attr_key` per span, groups by value.

    distinct_traces=True  → count distinct trace_ids per value (trace_count)
    distinct_traces=False → count span occurrences per value (span_count)

    Returns [] (with a log) if ClickHouse is not enabled, and raises
    ``TraceAttributesUnavailable`` when the read fails. ``ValueError``
    without a project.

    A skill file-read evidence key, or a ``fi`` / ``fi.skill`` container that
    can hold it, reads nothing: callers refuse such a key before asking. Every
    other bucket value is returned as the other span read paths serve it.
    """
    pid = _require_project(project_id)
    ids = [str(t) for t in trace_ids if t]
    if not ids or not attr_key:
        return []
    if reserved_value_key(attr_key):
        logger.info("attribute_aggregation_reserved_key_refused")
        return []
    if not is_clickhouse_enabled():
        logger.info(
            "ch_unavailable_for_attribute_aggregation",
            attr_key=attr_key,
        )
        return []

    count_expr = "uniqExact(trace_id)" if distinct_traces else "count()"
    query = f"""
        WITH vals AS (
            SELECT trace_id,
                   toString(attrs_string[%(key)s]) AS value
            FROM spans
            WHERE project_id = %(pid)s AND is_deleted = 0
              AND trace_id IN %(trace_ids)s
              AND mapContains(attrs_string, %(key)s)

            UNION ALL

            SELECT trace_id,
                   toString(attrs_number[%(key)s]) AS value
            FROM spans
            WHERE project_id = %(pid)s AND is_deleted = 0
              AND trace_id IN %(trace_ids)s
              AND mapContains(attrs_number, %(key)s)

            UNION ALL

            SELECT trace_id,
                   toString(attrs_bool[%(key)s]) AS value
            FROM spans
            WHERE project_id = %(pid)s AND is_deleted = 0
              AND trace_id IN %(trace_ids)s
              AND mapContains(attrs_bool, %(key)s)
        )
        SELECT value, {count_expr} AS cnt
        FROM vals
        GROUP BY value
        ORDER BY cnt DESC
    """
    params = {"key": attr_key, "trace_ids": ids, "pid": pid}

    try:
        client = ClickHouseClient()
        rows, _column_types, query_time_ms = client.execute_read(
            query,
            params,
            timeout_ms=_READ_TIMEOUT_MS,
            settings=_read_settings(max_result_rows=_READ_MAX_RESULT_ROWS),
        )
    except Exception as e:
        logger.warning(
            "ch_attribute_aggregation_failed",
            error=str(e),
            attr_key=attr_key,
        )
        raise TraceAttributesUnavailable(TRACE_ATTRIBUTES_READ_FAILED) from e

    logger.info(
        "attribute_aggregation_fetched",
        attr_key=attr_key,
        bucket_count=len(rows),
        distinct_traces=distinct_traces,
        query_time_ms=query_time_ms,
    )
    buckets: list[AttributeBucket] = []
    for row in rows:
        for value in _served_values(attr_key, [row[0]]):
            buckets.append(AttributeBucket(value=value, count=row[1]))
    return buckets


@dataclass(frozen=True)
class TraceProperty:
    """A text attribute that sorts traces into groups: its values, each with
    the traces that carry it on any span."""

    key: str
    values: dict[str, frozenset[str]]


# What a span says and whom it is about sort no traces, and the bookkeeping of
# the instrumentation does so in no useful way.
_NO_PROPERTY = "|".join(
    [
        *(f"^{re.escape(prefix)}" for prefix in UNSUPPORTED_USER_ATTRIBUTE_PREFIXES),
        *(f"^{re.escape(key)}$" for key in sorted(PROMOTED_KEYS)),
        r"^gen_ai\.(prompt|completion)\.[0-9]",
        r"^(fi|telemetry|otel)\.",
        r"\.span\.kind$",
        r"(^|[._])(id|ids|uuid)$",
    ]
)
_MAX_GROUP_NAME = 60
_MAX_PROPERTIES = 50
PROPERTY_READ_TIMEOUT_MS = 5_000


def properties_of_traces(
    project_id: str,
    trace_ids: Iterable[str],
    *,
    since: datetime,
    until: datetime,
    min_traces: int,
) -> list[TraceProperty]:
    """The text attributes that sort ``trace_ids`` into groups, by any live
    span of a trace and regardless of capitals, as a list filtered by the same
    value does. A group has at least ``min_traces`` traces.

    An attribute is a property when most of the traces that have it are in such
    a group: a free text or an id is another one each time. The most frequent
    ``_MAX_PROPERTIES`` come back. ``since`` and ``until`` bound when the spans
    began. ``ValueError`` without a project, ``TraceAttributesUnavailable``
    when the read fails.
    """
    pid = _require_project(project_id)
    ids = [str(t) for t in trace_ids if t]
    if not ids or not is_clickhouse_enabled():
        return []

    query = """
        SELECT key,
               arrayFilter(one -> one.1 != '' AND length(one.2) >= %(min_traces)s,
                           groupArray((shown, traces))) AS found,
               length(arrayDistinct(arrayFlatten(groupArray(traces)))) AS carried,
               length(arrayDistinct(arrayFlatten(
                   arrayMap(one -> one.2, found)))) AS sorted
        FROM (
            SELECT key,
                   lowerUTF8(if(lengthUTF8(value) <= %(max_name)s, value, ''))
                       AS folded,
                   any(if(lengthUTF8(value) <= %(max_name)s, value, '')) AS shown,
                   groupUniqArray(toString(trace_id)) AS traces
            FROM spans
            ARRAY JOIN attrs_string.keys AS key, attrs_string.values AS value
            PREWHERE project_id = %(pid)s
              AND start_time >= toDateTime64(%(since)s, 6, 'UTC')
              AND start_time < toDateTime64(%(until)s, 6, 'UTC')
            WHERE is_deleted = 0 AND trace_id IN %(tids)s
              AND NOT match(key, %(no_property)s)
            GROUP BY key, folded
        )
        GROUP BY key
        HAVING length(found) > 0 AND 2 * sorted >= carried
        ORDER BY carried DESC, key
        LIMIT %(max_keys)s
    """
    params = {
        "pid": pid,
        "tids": ids,
        "since": since.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f"),
        "until": until.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f"),
        "min_traces": min_traces,
        "max_name": _MAX_GROUP_NAME,
        "no_property": _NO_PROPERTY,
        "max_keys": _MAX_PROPERTIES,
    }
    try:
        rows, _types, query_time_ms = ClickHouseClient().execute_read(
            query,
            params,
            timeout_ms=PROPERTY_READ_TIMEOUT_MS,
            settings={
                **_read_settings(max_result_rows=_MAX_PROPERTIES),
                "max_threads": 4,
            },
        )
    except Exception as e:
        logger.warning(
            "ch_trace_properties_failed", error=str(e), trace_count=len(ids)
        )
        raise TraceAttributesUnavailable(TRACE_ATTRIBUTES_READ_FAILED) from e
    logger.info(
        "trace_properties_fetched",
        trace_count=len(ids),
        key_count=len(rows),
        query_time_ms=query_time_ms,
    )
    found = []
    for key, groups, *_ in rows:
        values = {
            served: frozenset(traces)
            for value, traces in groups
            for served in _served_values(key, [value])
        }
        if values:
            found.append(TraceProperty(key=key, values=values))
    return found


def trace_ids_with_simulator_call_execution_id(
    project_id: str,
    trace_ids: Iterable[str],
) -> set[str]:
    """Return the subset of ``trace_ids`` that have at least one span in
    ``project_id`` carrying the ``fi.simulator.call_execution_id`` key in
    ``span_attributes`` (with a non-null value).

    Each span is judged by its newest version: a span whose newest version
    is deleted, or no longer carries the key, does not count. A string,
    number or boolean value is in the typed maps; any other value (null,
    array, object) is in ``attributes_extra``, whose copy of this key
    trajectory compaction never removes, so the answer is the same in every
    trajectory read state.

    Only ``project_id`` is read: the same trace id can be held by another
    project. Without a trace id nothing is read.

    Replaces the old ``Exists()`` subquery in
    ``tracer/utils/replay_session.py`` which used
    ``span_attributes__has_key`` + ``span_attributes__contains``.
    ``ValueError`` without a project.

    Returns an empty set (with a log) if ClickHouse is unavailable; a failed
    read raises.
    """
    pid = _require_project(project_id)
    trace_id_list = list(dict.fromkeys(str(t) for t in trace_ids if t))
    if not trace_id_list:
        return set()
    if not _ch_available():
        logger.info(
            "ch_unavailable_for_simulator_lookup",
            trace_count=len(trace_id_list),
        )
        return set()

    # Grouping by the sorting key gives one row per span, and argMax over
    # _version reads its newest version: neither a deleted span nor an older
    # version that still carried the key can count.
    query = f"""
        SELECT trace_id
        FROM (
            SELECT
                trace_id,
                argMax(is_deleted, _version) AS latest_deleted,
                argMax(
                    mapContains(attrs_string, %(key)s)
                    OR mapContains(attrs_number, %(key)s)
                    OR mapContains(attrs_bool, %(key)s)
                    OR JSONExtractRaw(attributes_extra, %(key)s) NOT IN ('', 'null'),
                    _version
                ) AS latest_marked
            FROM spans
            WHERE project_id = %(pid)s
              AND trace_id IN %(trace_ids)s
            GROUP BY {_SPAN_VERSION_KEY}
        )
        WHERE latest_deleted = 0 AND latest_marked = 1
        GROUP BY trace_id
    """
    client = get_clickhouse_client()
    found: set[str] = set()
    for start in range(0, len(trace_id_list), _TRACE_ID_BATCH):
        batch = tuple(trace_id_list[start : start + _TRACE_ID_BATCH])
        try:
            rows, _column_types, _query_time_ms = client.execute_read(
                query,
                {
                    "key": _SIMULATOR_CALL_KEY,
                    "pid": pid,
                    "trace_ids": batch,
                },
                timeout_ms=_READ_TIMEOUT_MS,
                settings=_read_settings(max_result_rows=len(batch)),
            )
        except Exception as e:
            logger.warning(
                "ch_simulator_lookup_failed",
                error=str(e),
                trace_count=len(trace_id_list),
            )
            raise
        found.update(str(row[0]) for row in rows)
    return found


def spans_by_eval_attribute_call_execution_ids(
    project_id: str,
    call_execution_ids: Iterable[str],
) -> dict[str, list[dict]]:
    """For each call_execution_id, return the spans in ``project_id`` whose
    ``eval_attributes`` contain
    ``{"fi.simulator.call_execution_id": <call_execution_id>}``.

    Output: ``{call_execution_id: [{"id": str, "trace_id": str,
                                    "eval_attributes": str (raw JSON)}, ...]}``.

    Replaces the OR-of-Q-objects against PG ``eval_attributes__contains``
    in ``simulate/views/run_test.py``. ``ValueError`` without a project.
    """
    pid = _require_project(project_id)
    ids = [str(c) for c in call_execution_ids if c]
    if not ids:
        return {}
    if not _ch_available():
        logger.info(
            "ch_unavailable_for_eval_attr_lookup",
            call_execution_count=len(ids),
        )
        return {}

    # On the v2 ``spans`` table ``eval_attributes`` is stored under
    # ``attributes_extra`` (String JSON); extract the scalar string value for
    # an exact match equivalent to PG ``eval_attributes @> '{"k": "v"}'``.
    query = """
        SELECT
            toString(id)        AS span_id,
            toString(trace_id)  AS trace_id,
            JSONExtractString(
                attributes_extra,
                'eval_attributes',
                'fi.simulator.call_execution_id'
            )                   AS call_exec_id,
            JSONExtractRaw(
                attributes_extra,
                'eval_attributes'
            )                   AS eval_attributes
        FROM spans
        WHERE project_id = %(pid)s
          AND is_deleted = 0
          AND JSONExtractString(
                attributes_extra,
                'eval_attributes',
                'fi.simulator.call_execution_id'
              ) IN %(ids)s
    """
    out: dict[str, list[dict]] = {}
    try:
        client = get_clickhouse_client()
        rows, _column_types, _query_time_ms = client.execute_read(
            query,
            {"pid": pid, "ids": ids},
            timeout_ms=_READ_TIMEOUT_MS,
            settings=_read_settings(max_result_rows=_READ_MAX_RESULT_ROWS),
        )
        for span_id, trace_id, call_exec_id, eval_attrs in rows:
            out.setdefault(call_exec_id, []).append(
                {
                    "id": span_id,
                    "trace_id": trace_id,
                    "eval_attributes": eval_attrs,
                }
            )
        return out
    except Exception as e:
        logger.warning(
            "ch_eval_attr_lookup_failed",
            error=str(e),
            call_execution_count=len(ids),
        )
        return {}
