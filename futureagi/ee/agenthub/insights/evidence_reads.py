"""The TrajectDB statements of an evidence snapshot, and the shape of their rows.

``EvidenceQueryBuilder`` writes the statements, all inside the run's project.
``own_attributes`` and ``content_row`` turn a content row into what
``evidence`` renders. No statement runs here.

What TrajectDB 1.14.2 does that these statements depend on:

* It holds one state of a span. A span sent again replaces the stored one and
  a deleted span is gone from every read, so nothing is collapsed by version.
* ``attributes`` holds the sender's attributes and, beside them, every column
  the schema adds to ``spans`` and the top-level members of ``metadata``,
  ``resource_attrs`` and ``attributes_extra``. ``STORAGE_ATTRIBUTES`` and
  ``own_attributes`` take those out again.
* A root's ``parent_span_id`` is NULL, and a missing map key reads as NULL.
* ``trace_id = '...'`` is served by an index. ``trace_id IN (...)`` and an
  ``OR`` of ids are not: they walk the project, and a hundred times slower as
  soon as a statement needs whole spans. Spans are therefore read as a
  ``UNION ALL`` of single traces, of which one statement takes at most 32.
* A plain aggregate of built-in columns is fast over an ``IN`` list too, and so
  is comparing ``attributes['ingested_at_ns']`` with a number. Naming the
  ``ingested_at_ns`` column, any function of an attribute, or ``upper(status)``
  decodes each span whole. A span without the attribute compares as NULL, so
  the fast form can only count.
* A statement's ``SETTINGS`` are ignored: the client's deadline and reply limit
  bound a read, never the SQL.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

# The columns the writers fill beside a span's own attributes. The collector
# stores a sender's attribute of such a name as ``attr.<name>`` (``reserved.go``)
# and the Python writer keeps its value in ``attributes_extra``.
STORAGE_ATTRIBUTES = (
    "_peerdb_is_deleted",
    "_peerdb_version",
    "_version",
    "attributes_extra",
    "cost_unknown",
    "custom_eval_config_id",
    "end_user_id",
    "environment",
    "eval_status",
    "fi.is_root",
    "fi.tags",
    "id",
    "ingested_at_ns",
    "input",
    "input_item_hashes",
    "input_length",
    "is_deleted",
    "item_scope_id",
    "metadata",
    "observation_type",
    "org_id",
    "output",
    "output_item_hashes",
    "output_length",
    "payload_encoding",
    "payload_envelope",
    "project_id",
    "project_version_id",
    "prompt_version",
    "release",
    "resource_attrs",
    "semconv_source",
    "service_name",
    "tool_def_hashes",
    "trace_name",
    "trace_session_id",
    "workspace_id",
)
# The server stores input + output as the total; a reported total that differs
# is kept in this attribute.
TOTAL_TOKENS_ATTRIBUTE = "gen_ai.usage.total_tokens"
# An attribute up to this long is always read, also past the span's allowance:
# a number or a boolean has no part to cut.
_ALWAYS_READ_CHARS = 32
# What one statement reads: single traces, and spans of them.
MAX_STATEMENT_TRACES = 30
MAX_CONTENT_SPANS = 200
MAX_SIZE_SPANS = 1_000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FINAL_STATUSES = frozenset({"OK", "ERROR"})

SpanKey = tuple[str, str]


def epoch_ns(moment: datetime) -> int:
    """UTC epoch nanoseconds, without float rounding; a naive time is UTC."""
    aware = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    since = aware - _EPOCH
    return (since.days * 86_400 + since.seconds) * 10**9 + since.microseconds * 1_000


def moment(ns: Any) -> datetime | None:
    """The naive UTC time of epoch nanoseconds, to the microsecond."""
    if ns is None:
        return None
    return (_EPOCH + timedelta(microseconds=int(ns) // 1_000)).replace(tzinfo=None)


def _literals(values: Sequence[str]) -> str:
    """This module's own names as a SQL list."""
    return ", ".join(f"'{value}'" for value in values)


_STORAGE_SQL = _literals(STORAGE_ATTRIBUTES)


def _extra_value_sql(column: str, key: str) -> str:
    """One member of an ``attributes_extra`` object as text: a string value
    unescaped, any other value as compact JSON, absent or null as ''."""
    return (
        f"multiIf(position({column}, '\"{key}\"') = 0, '', "
        f"JSONType({column}, '{key}') = 'String', "
        f"ifNull(JSONExtractString({column}, '{key}'), ''), "
        f"JSONType({column}, '{key}') = 'Null', '', "
        f"ifNull(JSONExtractRaw({column}, '{key}'), ''))"
    )


# The payload copies the collector leaves in ``attributes_extra`` are taken out
# of it only where the server can read the document; ``content_row`` does it
# for the rest (a lone surrogate, a number past the double range).
_EXTRA_REST_SQL = """
                    if(
                        (position(full_extra, '"input.value"') > 0
                         OR position(full_extra, '"output.value"') > 0)
                        AND JSONType(full_extra) = 'Object',
                        concat('{', arrayStringConcat(arrayMap(
                            kv -> concat(toJSONString(kv.1), ':', kv.2),
                            arrayFilter(
                                kv -> kv.1 NOT IN ('input.value', 'output.value'),
                                JSONExtractKeysAndValuesRaw(full_extra))),
                            ','), '}'),
                        full_extra
                    )"""

# The sender's attributes as ``(chars, key)``, the smallest first.
_RANKED_SQL = f"""
                    arraySort(p -> (p.1, p.2), arrayMap(
                        k -> (lengthUTF8(ifNull(toString(attributes[k]), '')), k),
                        arrayFilter(
                            k -> k NOT IN ({_STORAGE_SQL})
                                AND indexOf(extra_keys, k) = 0,
                            mapKeys(attributes))))"""

_STATS_COLUMNS = """trace_id,
                count() AS span_count,
                countIf(status IN ('ERROR', 'Error', 'error')) AS error_count,
                min(start_ns) AS trace_start_ns,
                max(end_ns) AS trace_end_ns"""

_HEAVY_COLUMNS = """
                substringUTF8(full_input, 1, %(evidence_heavy_chars)s) AS input,
                lengthUTF8(full_input) AS input_chars,
                substringUTF8(full_output, 1, %(evidence_heavy_chars)s) AS output,
                lengthUTF8(full_output) AS output_chars,
                if(full_input_value = full_input, '',
                    substringUTF8(full_input_value, 1, %(evidence_heavy_chars)s))
                    AS input_value,
                if(full_input_value = full_input, 0, lengthUTF8(full_input_value))
                    AS input_value_chars,
                if(full_output_value = full_output, '',
                    substringUTF8(full_output_value, 1, %(evidence_heavy_chars)s))
                    AS output_value,
                if(full_output_value = full_output, 0,
                    lengthUTF8(full_output_value)) AS output_value_chars,
                substringUTF8(full_events, 1, %(evidence_heavy_chars)s)
                    AS span_events,
                lengthUTF8(full_events) AS span_events_chars,
                substringUTF8(extra_rest, 1, %(evidence_heavy_chars)s)
                    AS attributes_extra,
                lengthUTF8(extra_rest) AS attributes_extra_chars,
                substringUTF8(full_metadata, 1, %(evidence_heavy_chars)s)
                    AS metadata_json,
                lengthUTF8(full_metadata) AS metadata_chars,
                substringUTF8(full_resource, 1, %(evidence_heavy_chars)s)
                    AS resource_attrs_json,
                lengthUTF8(full_resource) AS resource_attrs_chars,
                attr_keys,
                attr_sizes,
                arrayMap(
                    (size, key, place) -> multiIf(
                        size > %(evidence_always_chars)s
                            AND attr_total > %(evidence_heavy_chars)s
                            AND arraySum(arraySlice(attr_sizes, 1, place - 1))
                                >= %(evidence_heavy_chars)s, '',
                        size > %(evidence_heavy_chars)s, substringUTF8(
                            toString(attributes[key]), 1, %(evidence_heavy_chars)s),
                        toJSONString(attributes[key])),
                    attr_sizes, attr_keys, arrayEnumerate(attr_keys)) AS attr_values,"""


class EvidenceQueryBuilder:
    """Statements for one unit, all pinned to the run's project.

    With an ``ingest_cutoff`` (epoch nanoseconds) a statement reads only spans
    last written by then, so a span that arrives later is not in any read of
    the unit (another pod, a rebuild). A span written again after the cutoff
    leaves the unit too: its earlier state no longer exists."""

    TABLE = "spans"
    UNIT_COLUMNS = {"session": "trace_session_id", "user": "end_user_id"}

    def __init__(self, *, project_id: str, ingest_cutoff: int | None = None):
        self.project_id = project_id
        self.ingest_cutoff = None if ingest_cutoff is None else int(ingest_cutoff)

    def _scope(self, params: dict[str, Any], *, as_of: bool = True) -> str:
        """The project, live spans only and, with ``as_of``, the cutoff."""
        params["evidence_project_id"] = self.project_id
        scope = "project_id = %(evidence_project_id)s\n              AND is_deleted = 0"
        if as_of and self.ingest_cutoff is not None:
            params["evidence_ingest_cutoff"] = self.ingest_cutoff
            scope += (
                "\n              AND ifNull(ingested_at_ns, 0)"
                " <= %(evidence_ingest_cutoff)s"
            )
        return scope

    def roster_query(
        self,
        *,
        kind: str,
        lookup_ids: Sequence[str],
        since: datetime | None,
        until: datetime | None,
        limit: int,
    ) -> tuple[str, dict[str, Any]]:
        """Root spans that name one of the ids, the newest first."""
        column = self.UNIT_COLUMNS[kind]
        params: dict[str, Any] = {"evidence_lookup_ids": tuple(lookup_ids)}
        scope = self._scope(params)
        for name, op, value in (("since", ">=", since), ("until", "<=", until)):
            if value is not None:
                params[f"evidence_{name}_ns"] = epoch_ns(value)
                scope += f"\n              AND start_ns {op} %(evidence_{name}_ns)s"
        return (
            f"""
            /* insights_evidence:roster */
            SELECT trace_id, start_ns, trace_session_id, end_user_id, org_id
            FROM {self.TABLE}
            WHERE {scope}
              AND {column} IN %(evidence_lookup_ids)s
              AND ifNull(parent_span_id, '') = ''
            ORDER BY start_ns DESC, trace_id DESC
            LIMIT {int(limit)}
            """,
            params,
        )

    def trace_stats_query(self, trace_ids: Sequence[str]) -> tuple[str, dict[str, Any]]:
        """Span and error counts and the time span of each trace, all its live
        spans counted. ``late_spans`` are those written after the cutoff: a
        trace with any is counted again by ``trace_stats_as_of_query``."""
        params: dict[str, Any] = {"evidence_trace_ids": tuple(trace_ids)}
        scope = self._scope(params, as_of=False)
        late = "0"
        if self.ingest_cutoff is not None:
            params["evidence_ingest_cutoff"] = self.ingest_cutoff
            late = "countIf(attributes['ingested_at_ns'] > %(evidence_ingest_cutoff)s)"
        return (
            f"""
            /* insights_evidence:trace_stats */
            SELECT {_STATS_COLUMNS}, {late} AS late_spans
            FROM {self.TABLE}
            WHERE {scope}
              AND trace_id IN %(evidence_trace_ids)s
            GROUP BY trace_id
            LIMIT {len(trace_ids) + 1}
            """,
            params,
        )

    def trace_stats_as_of_query(
        self, trace_ids: Sequence[str]
    ) -> tuple[str, dict[str, Any]]:
        """``trace_stats_query`` without the spans written after the cutoff; a
        trace with no other span has no row."""
        params: dict[str, Any] = {}
        branches = self._each_trace(
            _STATS_COLUMNS, trace_ids, params, "GROUP BY trace_id"
        )
        return f"/* insights_evidence:trace_stats_as_of */\n{branches}", params

    def _each_trace(
        self,
        columns: str,
        traces: Sequence[str] | Mapping[str, Sequence[str]],
        params: dict[str, Any],
        tail: str = "",
    ) -> str:
        """``columns`` of the spans of each trace, or of the named spans of
        each, as one branch of a ``UNION ALL`` per trace."""
        if not traces or len(traces) > MAX_STATEMENT_TRACES:
            raise ValueError("evidence statement has no trace or too many")
        scope = self._scope(params)
        branches = []
        for index, trace_id in enumerate(traces):
            params[f"evidence_trace_{index}"] = str(trace_id)
            spans = ""
            if isinstance(traces, Mapping):
                params[f"evidence_spans_{index}"] = tuple(map(str, traces[trace_id]))
                spans = f"\n              AND span_id IN %(evidence_spans_{index})s"
            branches.append(
                f"""
            SELECT {columns}
            FROM {self.TABLE}
            WHERE {scope}
              AND trace_id = %(evidence_trace_{index})s{spans}
            {tail}"""
            )
        return "\n            UNION ALL".join(branches)

    def identity_query(
        self, trace_ids: Sequence[str], *, limit: int
    ) -> tuple[str, dict[str, Any]]:
        """What ordering and selection need of every span of the traces, in no
        order: the caller sorts, and refuses a reply that reaches the limit."""
        params: dict[str, Any] = {}
        columns = """
                trace_id,
                span_id,
                start_ns,
                ifNull(parent_span_id, '') AS parent_id,
                if(ifNull(observation_type, '') = '', lower(kind), observation_type)
                    AS span_kind,
                status,
                ifNull(_version, 0) AS span_version"""
        return (
            f"""
            /* insights_evidence:identity */
            SELECT trace_id, span_id, start_ns, parent_id, span_kind, status,
                span_version
            FROM ({self._each_trace(columns, trace_ids, params)}
            ) AS unit_spans
            LIMIT {int(limit)}
            """,
            params,
        )

    def _spans(
        self, columns: str, keys: Sequence[SpanKey], params: dict[str, Any]
    ) -> str:
        traces: dict[str, list[str]] = {}
        for trace_id, span_id in keys:
            traces.setdefault(trace_id, []).append(span_id)
        return self._each_trace(columns, traces, params)

    def size_query(self, keys: Sequence[SpanKey]) -> tuple[str, dict[str, Any]]:
        """The size of every column a content read of the spans returns, so the
        unit's read budget charges all of it. It decodes each span, so it is
        asked for the selected spans only."""
        if not keys or len(keys) > MAX_SIZE_SPANS:
            raise ValueError("evidence size batch is empty or unbounded")
        params: dict[str, Any] = {}
        extra = "ifNull(attributes_extra, '')"
        # Measured in each branch, so no content is carried out of it.
        columns = f"""
                trace_id,
                span_id,
                lengthUTF8(ifNull(input, '')) AS input_chars,
                lengthUTF8(ifNull(output, '')) AS output_chars,
                length({extra}) AS extra_bytes,
                lengthUTF8({_extra_value_sql(extra, "input.value")})
                    AS input_value_chars,
                lengthUTF8({_extra_value_sql(extra, "output.value")})
                    AS output_value_chars,
                length(ifNull(toJSONString(events), '')) AS events_bytes,
                arraySum(arrayMap(
                    (k, v) -> if(k IN ({_STORAGE_SQL}), 0,
                        length(ifNull(toString(v), ''))),
                    mapKeys(attributes), mapValues(attributes)))
                    AS attrs_value_bytes,
                arraySum(arrayMap(
                    k -> if(k IN ({_STORAGE_SQL}), 0, length(k) + 24),
                    mapKeys(attributes))) AS attrs_key_bytes,
                length(ifNull(metadata, '')) AS metadata_bytes,
                length(ifNull(status_message, '')) AS status_bytes"""
        return (
            f"/* insights_evidence:sizes */{self._spans(columns, keys, params)}",
            params,
        )

    def content_query(
        self, keys: Sequence[SpanKey], *, heavy_chars: int, status_chars: int
    ) -> tuple[str, dict[str, Any]]:
        """Content of exact spans.

        With ``heavy_chars`` > 0 every field is read, cut at that many chars
        with its full length returned, so a cut is recorded rather than hidden.
        The attributes come back smallest first with their sizes; together they
        share one such allowance, which ``own_attributes`` deals out.
        ``input.value`` and ``output.value`` leave ``attributes_extra``: the
        collector copies them into the input/output columns, so they come back
        as ``input_value``/``output_value`` only when they differ from the
        column (empty otherwise).

        With ``heavy_chars`` = 0 only the span's scalars and its status message
        (cut at ``status_chars``) are read; the size read measured the rest."""
        if not keys or len(keys) > MAX_CONTENT_SPANS:
            raise ValueError("evidence content batch is empty or unbounded")
        params: dict[str, Any] = {"evidence_status_chars": int(status_chars)}
        scalars = f"""
                    trace_id,
                    span_id,
                    start_ns,
                    end_ns,
                    name,
                    model,
                    provider,
                    duration_ms,
                    input_tokens,
                    output_tokens,
                    total_tokens,
                    attributes['{TOTAL_TOKENS_ATTRIBUTE}'] AS reported_total_tokens,
                    cost_usd,
                    status,
                    ifNull(status_message, '') AS full_status_message,
                    trace_session_id,
                    end_user_id,
                    org_id"""
        heavy = int(heavy_chars) > 0
        if heavy:
            params["evidence_heavy_chars"] = int(heavy_chars)
            params["evidence_always_chars"] = _ALWAYS_READ_CHARS
            columns = f"""{scalars},
                    attributes,
                    ifNull(input, '') AS full_input,
                    ifNull(output, '') AS full_output,
                    ifNull(toJSONString(events), '') AS full_events,
                    ifNull(attributes_extra, '') AS full_extra,
                    ifNull(metadata, '') AS full_metadata,
                    ifNull(resource_attrs, '') AS full_resource,
                    arrayMap(kv -> kv.1, JSONExtractKeysAndValuesRaw(
                        ifNull(attributes_extra, ''))) AS extra_keys"""
            source = f"""
                SELECT
                    *,
                    arrayMap(p -> p.1, attr_ranked) AS attr_sizes,
                    arrayMap(p -> p.2, attr_ranked) AS attr_keys,
                    arraySum(arrayMap(p -> p.1, attr_ranked)) AS attr_total
                FROM (
                SELECT
                    *,
                    {_extra_value_sql("full_extra", "input.value")}
                        AS full_input_value,
                    {_extra_value_sql("full_extra", "output.value")}
                        AS full_output_value,{_EXTRA_REST_SQL} AS extra_rest,
                    {_RANKED_SQL} AS attr_ranked
                FROM ({self._spans(columns, keys, params)}
                ) AS stored_spans
                ) AS ranked_spans"""
        else:
            source = self._spans(scalars, keys, params)
        return (
            f"""
            /* insights_evidence:content */
            SELECT{_HEAVY_COLUMNS if heavy else ""}
                trace_id,
                span_id,
                start_ns,
                end_ns,
                name,
                model,
                provider,
                duration_ms,
                input_tokens,
                output_tokens,
                total_tokens,
                reported_total_tokens,
                cost_usd,
                status,
                substringUTF8(full_status_message, 1, %(evidence_status_chars)s)
                    AS status_message,
                lengthUTF8(full_status_message) AS status_message_chars,
                trace_session_id,
                end_user_id,
                org_id
            FROM ({source}
            ) AS evidence_spans
            LIMIT {len(keys) + 1}
            """,
            params,
        )

    def remap_query(self, kind: str, ids: Sequence[str]) -> tuple[str, dict[str, Any]]:
        """Every ``(old_id, new_id)`` of the groups that one of the ids is in."""
        table = f"{'trace_session' if kind == 'session' else 'end_user'}_id_remap"
        return (
            f"""
            /* insights_evidence:remap */
            SELECT old_id, new_id
            FROM {table}
            WHERE new_id IN %(evidence_remap_ids)s
               OR new_id IN (
                   SELECT new_id FROM {table}
                   WHERE old_id IN %(evidence_remap_ids)s
               )
            """,
            {"evidence_remap_ids": tuple(ids)},
        )


# --------------------------------------------------------------------------- #
# Rows
# --------------------------------------------------------------------------- #
def _json_object(text: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def own_attributes(
    row: Mapping[str, Any], heavy_chars: int
) -> tuple[dict[str, Any], dict[str, int], int]:
    """``(attributes, cut, chars)`` of a content row: the sender's attributes,
    the source size of each one that was cut, and the size of all its texts.

    The attributes share one allowance of ``heavy_chars``. They are dealt out
    smallest first, so what is cut is the largest; a number or a boolean is
    never cut. An attribute that only repeats a member of the span's metadata
    or resource was put there by the server and is left out."""
    copies = [
        _json_object(row.get("metadata_json")),
        _json_object(row.get("resource_attrs_json")),
    ]
    attributes: dict[str, Any] = {}
    cut: dict[str, int] = {}
    chars = spent = 0
    for key, size, text in zip(
        row.get("attr_keys") or (),
        row.get("attr_sizes") or (),
        row.get("attr_values") or (),
        strict=True,
    ):
        key, size, text = str(key), int(size), str(text or "")
        left = max(0, heavy_chars - spent)
        spent += size
        # A value longer than the allowance comes back as cut text, any other
        # one as JSON, and one past the spent allowance as nothing.
        value = text if size > heavy_chars or not text else json.loads(text)
        if isinstance(value, str):
            if size > left:
                value = value[:left]
                cut[key] = size
            elif any(key in copy and copy[key] == value for copy in copies):
                continue
            chars += size
        elif any(key in copy and copy[key] == value for copy in copies):
            continue
        attributes[key] = value
    return attributes, cut, chars


def content_row(row: Mapping[str, Any], heavy_chars: int) -> dict[str, Any]:
    """A content row with the names, times and attributes ``evidence`` reads."""
    start_ns, end_ns = int(row["start_ns"]), int(row.get("end_ns") or 0)
    ended = (
        end_ns > start_ns
        or float(row.get("duration_ms") or 0) > 0
        or str(row.get("status") or "").upper() in _FINAL_STATUSES
    )
    total = row.get("reported_total_tokens")
    try:
        total = int(float(total)) if total is not None else None
    except (TypeError, ValueError, OverflowError):
        total = None
    shaped = {
        **row,
        "id": row["span_id"],
        "start_time": moment(start_ns),
        # An absent end time is stored as the start time.
        "end_time": moment(end_ns) if end_ns and ended else None,
        "latency_ms": row.get("duration_ms"),
        "prompt_tokens": row.get("input_tokens"),
        "completion_tokens": row.get("output_tokens"),
        "total_tokens": row.get("total_tokens") if total is None else total,
        "cost": row.get("cost_usd"),
    }
    if heavy_chars > 0:
        attributes, cut, chars = own_attributes(row, heavy_chars)
        shaped["attributes"] = attributes
        shaped["attributes_cut"] = cut
        shaped["attributes_chars"] = chars
        for name in ("attr_keys", "attr_sizes", "attr_values"):
            shaped.pop(name, None)
    return shaped


__all__ = [
    "MAX_CONTENT_SPANS",
    "MAX_SIZE_SPANS",
    "MAX_STATEMENT_TRACES",
    "STORAGE_ATTRIBUTES",
    "EvidenceQueryBuilder",
    "content_row",
    "epoch_ns",
    "moment",
    "own_attributes",
]
