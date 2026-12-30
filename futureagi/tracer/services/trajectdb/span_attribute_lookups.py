"""Attribute questions about a trace or a set of traces.

Every read names its project: a trace id can exist in two of them. A failed read
raises, except where a function says otherwise; an empty answer means there is
nothing. Evidence of skill file reads is never returned
(``tracer.utils.skill_files_read``).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog

from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.attribute_reads import (
    AttributeReadSelector,
    contains_pattern,
)
from tracer.services.trajectdb.query_builders.filters import (
    FilterTranslationError,
    TrajectDbFilterCompiler,
)
from tracer.services.trajectdb.span_reader import (
    COLUMNS_AMONG_ATTRIBUTES,
    LIVE_SQL,
    SESSION_REMAP,
    SpanReadScope,
    TrajectDbSpanReader,
    batches,
    get_reader,
    to_ns,
)
from tracer.services.user_attribute_contract import (
    UNSUPPORTED_USER_ATTRIBUTE_PREFIXES,
)
from tracer.utils.skill_files_read import reserved_value_key, stored_file_attributes

logger = structlog.get_logger(__name__)

_READ_TIMEOUT_MS = 9_500
PROPERTY_READ_TIMEOUT_MS = 5_000
_TRACE_BATCH = 2_000
_MAX_BRANCHES = 32
# The names of a trace's attributes take reading its spans whole, 1.3 ms a trace.
# Of a larger set, this many traces say which attributes there are.
_NAMED_TRACES = 500
_ID_BATCH = 50
_SIMULATOR_CALL_KEY = "fi.simulator.call_execution_id"
_EVAL_ATTRIBUTES_KEY = "eval_attributes"
_OVERFLOW = "attributes['attributes_extra']"
# The code of a failed read, for logs and callers.
TRACE_ATTRIBUTES_READ_FAILED = "trace_attributes_read_failed"
# Attributes that hold the content of a model call.
PROMOTED_KEYS = frozenset(
    {
        "input.value",
        "span.input",
        "gen_ai.prompt",
        "gen_ai.input.messages",
        "output.value",
        "span.output",
        "gen_ai.completion",
        "gen_ai.output.messages",
    }
)


@dataclass(frozen=True)
class AttributeKey:
    key: str
    type: str  # "string" | "number" | "boolean"
    count: int


@dataclass(frozen=True)
class TraceAttribute:
    """A key with every value it has on the spans of a trace, as text."""

    key: str
    type: str  # "string" | "number" | "boolean"
    values: list[str]


@dataclass(frozen=True)
class AttributeBucket:
    value: str
    count: int


@dataclass(frozen=True)
class TraceProperty:
    """A text attribute that sorts traces into groups: its values, each with the
    traces that carry it on any span."""

    key: str
    values: dict[str, frozenset[str]]


class TraceAttributesUnavailable(RuntimeError):
    """The attributes could not be read, which is not the same as there being
    none. ``code`` is for logs and callers."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _require_project(project_id: Any) -> str:
    if not project_id or not str(project_id).strip():
        raise ValueError("project_id is required for a trace-keyed read")
    return str(project_id)


def _ids(values: Iterable[Any]) -> list[str]:
    return list(dict.fromkeys(str(value) for value in values if value))


def _reader(timeout_ms: int = _READ_TIMEOUT_MS) -> TrajectDbSpanReader:
    return get_reader(ReadDeadline.start(timeout_ms))


def _text(value: Any) -> str:
    """A stored scalar as a filter and a picker show it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    return "number" if isinstance(value, (int, float)) else "string"


def _served_values(key: str, values: Iterable[str]) -> list[str]:
    """The distinct values that may be served, cleaned as on every other path."""
    served: dict[str, None] = {}
    for value in values:
        kept = stored_file_attributes({key: value})
        if key in kept:
            clean = kept[key]
            text = clean if isinstance(clean, str) else json.dumps(clean, sort_keys=True)
            served[text] = None
    return list(served)


def _failed(event: str, exc: Exception, **fields: Any) -> TraceAttributesUnavailable:
    logger.error(
        event,
        error_code=TRACE_ATTRIBUTES_READ_FAILED,
        error_class=type(exc).__name__,
        **fields,
    )
    return TraceAttributesUnavailable(TRACE_ATTRIBUTES_READ_FAILED)


# -- keys and values -------------------------------------------------------------------


def list_attribute_keys_for_project(project_id: str) -> list[AttributeKey]:
    """The project's scalar attributes with their span counts, the most frequent
    first."""
    if not project_id:
        return []
    read = AttributeReadSelector(typed_only=True).discover_keys(
        [project_id], order_by_count_desc=True
    )
    return [AttributeKey(row.key, row.type, row.count) for row in read.rows]


def list_attributes_for_trace(project_id: str, trace_id: str) -> list[TraceAttribute]:
    """Every scalar attribute of the trace's live spans, by name. Two values say
    that the spans differ."""
    project = _require_project(project_id)
    if not trace_id:
        return []
    try:
        spans = _reader().by_traces(
            SpanReadScope.of(project_id=project),
            [trace_id],
            ["attrs_string", "attrs_number", "attrs_bool"],
        )
    except Exception as exc:
        raise _failed(
            "trace_attributes_lookup_failed", exc, project_id=project, trace_id=trace_id
        ) from exc
    found: dict[str, dict[str, None]] = {}
    types: dict[str, str] = {}
    for span in spans:
        for column, name in (
            ("attrs_string", "string"),
            ("attrs_number", "number"),
            ("attrs_bool", "boolean"),
        ):
            for key, value in span[column].items():
                types.setdefault(key, name)
                value = bool(value) if name == "boolean" else value
                found.setdefault(key, {})[_text(value)] = None
    return [
        TraceAttribute(key, types[key], served)
        for key in sorted(found)
        if (served := _served_values(key, found[key]))
    ]


def _names_by_trace(
    project: str, traces: Sequence[str], reader: TrajectDbSpanReader
) -> Counter[str]:
    """How many of the traces carry each scalar attribute. Of more than
    ``_NAMED_TRACES`` only as many are read, evenly spread over the list."""
    if len(traces) > _NAMED_TRACES:
        step = len(traces) / _NAMED_TRACES
        traces = [traces[int(n * step)] for n in range(_NAMED_TRACES)]
    held: dict[str, set[str]] = {}
    for group in batches(traces, _MAX_BRANCHES):
        ids = {f"trace_{n}": trace for n, trace in enumerate(group)}
        branches = " UNION ALL ".join(
            "SELECT trace_id, mapKeys(attributes) AS names FROM spans "  # noqa: S608
            f"WHERE trace_id = {{{name}:String}} "
            f"AND project_id = {{project:String}} AND {LIVE_SQL}"
            for name in ids
        )
        for trace_id, names in reader.query(branches, {**ids, "project": project}):
            held.setdefault(str(trace_id), set()).update(names or ())
    return Counter(
        name
        for names in held.values()
        for name in names
        if name and name not in COLUMNS_AMONG_ATTRIBUTES
    )


def _traces_with(
    project: str, traces: Sequence[str], keys: Sequence[str], reader: TrajectDbSpanReader
) -> Counter[str]:
    """How many of the traces carry each of ``keys``."""
    counts: Counter[str] = Counter()
    for group in batches(keys, _MAX_BRANCHES):
        names = {f"key_{n}": key for n, key in enumerate(group)}
        branches = " UNION ALL ".join(
            f"SELECT {number} AS k, uniqExact(trace_id) AS n FROM spans "  # noqa: S608
            f"WHERE project_id = {{project:String}} AND {LIVE_SQL} "
            f"AND trace_id IN {{traces:Array(String)}} "
            f"AND attributes[{{{name}:String}}] IS NOT NULL"
            for number, name in enumerate(names)
        )
        for batch in batches(traces, _TRACE_BATCH):
            for number, count in reader.query(
                branches, {**names, "project": project, "traces": batch}
            ):
                counts[group[int(number)]] += int(count)
    return counts


def list_attribute_keys_for_traces(
    project_id: str, trace_ids: Iterable[str]
) -> list[AttributeKey]:
    """The scalar attributes of these traces. ``count`` is how many of the traces
    carry the key, the most frequent first. Of a large set, an attribute that only
    a few traces carry can be missing."""
    project = _require_project(project_id)
    traces = _ids(trace_ids)
    if not traces:
        return []
    try:
        reader = _reader()
        counts = _names_by_trace(project, traces, reader)
        types = AttributeReadSelector(
            typed_only=True, wall_timeout_ms=reader.deadline.remaining_ms()
        ).types_of([project], sorted(counts))
        if len(traces) > _NAMED_TRACES:
            counts = _traces_with(project, traces, sorted(counts), reader)
    except Exception as exc:
        raise _failed(
            "batch_attribute_keys_failed", exc, project_id=project, traces=len(traces)
        ) from exc
    return [
        AttributeKey(key, types[key][0], count)
        for key, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        if count
    ]


def aggregate_attribute_over_traces(
    project_id: str,
    trace_ids: Iterable[str],
    attr_key: str,
    distinct_traces: bool = True,
) -> list[AttributeBucket]:
    """How the traces split over the values of an attribute: the traces that carry
    each value, or with ``distinct_traces=False`` the spans."""
    project = _require_project(project_id)
    traces = _ids(trace_ids)
    if not traces or not attr_key:
        return []
    if reserved_value_key(attr_key):
        logger.info("attribute_aggregation_reserved_key_refused")
        return []
    counts: Counter[str] = Counter()
    counted = "uniqExact(trace_id)" if distinct_traces else "count()"
    try:
        reader = _reader()
        for batch in batches(traces, _TRACE_BATCH):
            for value, count in reader.query(
                f"SELECT attributes[{{key:String}}] AS v, {counted} AS n "  # noqa: S608
                f"FROM spans WHERE project_id = {{project:String}} AND {LIVE_SQL} "
                "AND trace_id IN {traces:Array(String)} "
                "AND attributes[{key:String}] IS NOT NULL GROUP BY v",
                {"key": attr_key, "project": project, "traces": batch},
            ):
                counts[_text(value)] += int(count)
    except Exception as exc:
        raise _failed(
            "attribute_aggregation_failed", exc, project_id=project, traces=len(traces)
        ) from exc
    return [
        AttributeBucket(served, count)
        for value, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        for served in _served_values(attr_key, [value])
    ]


# -- a trace set narrowed by filters -----------------------------------------------------


def _with_merged_sessions(
    reader: TrajectDbSpanReader, filters: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """A filter that names a session also names the ids it was merged from."""
    out = []
    for item in filters:
        config = item.get("filter_config") or {}
        operator = config.get("filter_op")
        if (
            item.get("column_id") in {"session_id", "trace_session_id"}
            and str(config.get("col_type") or "NORMAL").upper() == "NORMAL"
            and operator in {"equals", "in", "not_equals", "not_in"}
        ):
            value = config.get("filter_value")
            asked = value if isinstance(value, (list, tuple)) else [value]
            _, aliases = reader.resolve_ids(SESSION_REMAP, asked)
            item = {
                **item,
                "column_id": "trace_session_id",
                "filter_config": {
                    **config,
                    "filter_op": "not_in" if operator.startswith("not") else "in",
                    "filter_value": sorted(aliases),
                },
            }
        out.append(item)
    return out


def scoped_trace_ids(
    project_id: str, trace_ids: Iterable[str], filters: list[dict]
) -> list[str] | None:
    """Those of the traces with a span that meets every filter.

    ``filters`` is the list API's form: ``{column_id, filter_config}`` for a
    column, an attribute, an eval or an annotation. None when the answer is not
    known: the read failed, or a filter cannot be stated. The caller must not take
    that for the whole set.
    """
    project = _require_project(project_id)
    traces = _ids(trace_ids)
    if not traces or not filters:
        return traces
    # Heavy, and only needed here.
    from tracer.services.trajectdb.query_builders.trace_view_helpers import (
        SpanViewListBuilder,
    )

    def is_time(item: dict) -> bool:
        return SpanViewListBuilder.is_datetime_filter(item)

    try:
        reader = _reader()
        others = _with_merged_sessions(
            reader, [item for item in filters if not is_time(item)]
        )
        # The builder reads a list window from time filters; here they only say
        # when a matching span began.
        when, bound = TrajectDbFilterCompiler(alias="").compile(
            [item for item in filters if is_time(item)], strict=True
        )
        kept: set[str] = set()
        for batch in batches(traces, _TRACE_BATCH):
            # A list of traces beside a filter costs the product of the two. So the
            # filter reads every trace of the time these ones span, and the list is
            # applied here.
            low, high, spans = reader.query(
                "SELECT min(start_ns), max(start_ns), count() FROM spans "  # noqa: S608
                f"WHERE project_id = {{project:String}} AND {LIVE_SQL} "
                "AND trace_id IN {traces:Array(String)}",
                {"project": project, "traces": batch},
            )[0]
            if not int(spans):
                continue
            sql, params = SpanViewListBuilder(
                project_id=project, filters=others
            )._matching(int(low), int(high) + 1, columns="trace_id, start_ns")
            rows = reader.query(
                f"SELECT DISTINCT trace_id FROM ({sql}) AS matching WHERE {when}",  # noqa: S608
                {**params, **bound},
            )
            kept.update(str(row[0]) for row in rows)
    except Exception as exc:  # noqa: BLE001 - the caller reports that it is unknown
        logger.warning(
            "scoped_trace_ids_failed",
            project_id=project,
            error_class=type(exc).__name__,
            unsupported_filter=isinstance(exc, FilterTranslationError),
        )
        return None
    return [trace_id for trace_id in traces if trace_id in kept]


# -- attributes that sort traces into groups ----------------------------------------------

# What a span says and whom it is about sort no traces, and the bookkeeping of the
# instrumentation does so in no useful way.
_NO_PROPERTY = re.compile(
    "|".join(
        [
            *(f"^{re.escape(prefix)}" for prefix in UNSUPPORTED_USER_ATTRIBUTE_PREFIXES),
            *(f"^{re.escape(key)}$" for key in sorted(PROMOTED_KEYS)),
            r"^gen_ai\.(prompt|completion)\.[0-9]",
            r"^(fi|telemetry|otel)\.",
            r"\.span\.kind$",
            r"(^|[._])(id|ids|uuid)$",
        ]
    )
)
_MAX_GROUP_NAME = 60
_MAX_PROPERTIES = 50


def properties_of_traces(
    project_id: str,
    trace_ids: Iterable[str],
    *,
    since: datetime,
    until: datetime,
    min_traces: int,
) -> list[TraceProperty]:
    """The text attributes that sort these traces into groups of ``min_traces`` or
    more, whatever the capitals, by any live span that began in the window.

    An attribute is one when at least half of the traces that have it are in such
    a group: a free text or an id is another one each time. The
    ``_MAX_PROPERTIES`` that most traces have come back.
    """
    project = _require_project(project_id)
    traces = _ids(trace_ids)
    if not traces:
        return []
    found: list[tuple[int, str, dict[str, frozenset[str]]]] = []
    try:
        reader = _reader(PROPERTY_READ_TIMEOUT_MS)
        for key in sorted(_names_by_trace(project, traces, reader)):
            if _NO_PROPERTY.search(key):
                continue
            groups: dict[str, set[str]] = {}
            shown: dict[str, str] = {}
            for batch in batches(traces, _TRACE_BATCH):
                for value, trace_id in reader.query(
                    "SELECT attributes[{key:String}] AS v, trace_id FROM spans "  # noqa: S608
                    f"WHERE project_id = {{project:String}} AND {LIVE_SQL} "
                    "AND trace_id IN {traces:Array(String)} "
                    "AND start_ns >= {since:Int64} AND start_ns < {until:Int64} "
                    "AND attributes[{key:String}] IS NOT NULL GROUP BY v, trace_id",
                    {
                        "key": key,
                        "project": project,
                        "traces": batch,
                        "since": to_ns(since),
                        "until": to_ns(until),
                    },
                ):
                    if not isinstance(value, str):
                        continue
                    name = value if len(value) <= _MAX_GROUP_NAME else ""
                    groups.setdefault(name.lower(), set()).add(str(trace_id))
                    shown.setdefault(name.lower(), name)
            carried = set().union(*groups.values()) if groups else set()
            large = {
                shown[name]: frozenset(members)
                for name, members in groups.items()
                if name and len(members) >= min_traces
            }
            if large and 2 * len(frozenset().union(*large.values())) >= len(carried):
                found.append((len(carried), key, large))
    except Exception as exc:
        raise _failed(
            "trace_properties_failed", exc, project_id=project, traces=len(traces)
        ) from exc
    found.sort(key=lambda item: (-item[0], item[1]))
    properties = []
    for _, key, large in found[:_MAX_PROPERTIES]:
        values = {
            served: members
            for value, members in large.items()
            for served in _served_values(key, [value])
        }
        if values:
            properties.append(TraceProperty(key, values))
    return properties


# -- simulation calls ----------------------------------------------------------------------


def _json_object(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def trace_ids_with_simulator_call_execution_id(
    project_id: str, trace_ids: Iterable[str]
) -> set[str]:
    """Those of the traces with a live span that names a simulation call. A failed
    read raises."""
    project = _require_project(project_id)
    reader = _reader()
    found: set[str] = set()
    for batch in batches(_ids(trace_ids), _TRACE_BATCH):
        params = {
            "project": project,
            "traces": batch,
            "key": _SIMULATOR_CALL_KEY,
            "named": contains_pattern(f'"{_SIMULATOR_CALL_KEY}"'),
        }
        scope = (
            f"FROM spans WHERE project_id = {{project:String}} AND {LIVE_SQL} "
            "AND trace_id IN {traces:Array(String)}"
        )
        found.update(
            str(row[0])
            for row in reader.query(
                f"SELECT trace_id {scope} AND attributes[{{key:String}}] IS NOT NULL "
                "GROUP BY trace_id",
                params,
            )
        )
        # A list or an object under the key is kept as JSON.
        for trace_id, extra in reader.query(
            f"SELECT trace_id, {_OVERFLOW} AS v {scope} "
            f"AND {_OVERFLOW} LIKE {{named:String}} GROUP BY trace_id, v",
            params,
        ):
            if _json_object(extra).get(_SIMULATOR_CALL_KEY) is not None:
                found.add(str(trace_id))
    return found


def spans_by_eval_attribute_call_execution_ids(
    project_id: str, call_execution_ids: Iterable[str]
) -> dict[str, list[dict]]:
    """``{call: [{id, trace_id, eval_attributes}]}`` of the live spans whose
    ``eval_attributes`` name the call; ``eval_attributes`` is JSON text. A failed
    read is logged and answers with no call, as its one caller expects."""
    project = _require_project(project_id)
    calls = set(_ids(call_execution_ids))
    found: dict[str, list[dict]] = {}
    try:
        reader = _reader()
        for batch in batches(sorted(calls), _ID_BATCH):
            names = {f"call_{n}": contains_pattern(call) for n, call in enumerate(batch)}
            one_of = " OR ".join(f"{_OVERFLOW} LIKE {{{name}:String}}" for name in names)
            for span_id, trace_id, extra in reader.query(
                f"SELECT span_id, trace_id, {_OVERFLOW} AS v FROM spans "  # noqa: S608
                f"WHERE project_id = {{project:String}} AND {LIVE_SQL} "
                f"AND {_OVERFLOW} LIKE {{named:String}} AND ({one_of})",
                {
                    **names,
                    "project": project,
                    "named": contains_pattern(f'"{_SIMULATOR_CALL_KEY}"'),
                },
            ):
                evals = _json_object(_json_object(extra).get(_EVAL_ATTRIBUTES_KEY))
                call = evals.get(_SIMULATOR_CALL_KEY)
                if isinstance(call, str) and call in batch:
                    found.setdefault(call, []).append(
                        {
                            "id": str(span_id),
                            "trace_id": str(trace_id),
                            "eval_attributes": json.dumps(evals, ensure_ascii=False),
                        }
                    )
    except Exception as exc:  # noqa: BLE001 - see the docstring
        logger.warning(
            "eval_attribute_call_lookup_failed",
            error_class=type(exc).__name__,
            calls=len(calls),
        )
        return {}
    return found


__all__ = [
    "PROPERTY_READ_TIMEOUT_MS",
    "TRACE_ATTRIBUTES_READ_FAILED",
    "AttributeBucket",
    "AttributeKey",
    "TraceAttribute",
    "TraceAttributesUnavailable",
    "TraceProperty",
    "aggregate_attribute_over_traces",
    "list_attribute_keys_for_project",
    "list_attribute_keys_for_traces",
    "list_attributes_for_trace",
    "properties_of_traces",
    "scoped_trace_ids",
    "spans_by_eval_attribute_call_execution_ids",
    "trace_ids_with_simulator_call_execution_id",
]
