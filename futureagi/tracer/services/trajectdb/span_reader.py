"""Read spans from TrajectDB.

``TrajectDbSpanReader`` has the methods and the field names of the reader it
replaces, so a caller changes only its import. It never writes.

How a read runs. TrajectDB 1.14.2 answers some columns from narrow column files
and others by reading the span whole, and only ``trace_id = x`` finds spans
without walking the project. A list of trace ids next to a whole span costs the
product of the two (1,000 ids over 40,000 spans: 6 s, against 20 ms for narrow
columns). So a read runs in two steps: ``index`` finds the spans by narrow
columns only, without ORDER BY, and ``load`` reads the rest one trace at a time,
up to 32 traces in one statement. Rows are ordered here.

What a statement in this module has to respect:

* A root's ``parent_span_id`` is NULL. ``= ''`` matches nothing.
* A missing attribute is NULL, and ``NULL != 'none'`` is not true. Compare with
  ``IS NULL OR``: ``ifNull(...)`` around an attribute reads every span whole.
* ``FROM spans`` without an alias: with one, every column is read the slow way
  (2 s where 10 ms do).
* ``attrs_string`` and its siblings can be subscripted but not selected; the
  whole map is only in ``attributes``.
* A column added by ``schema/001`` is also in that map, and there it is narrow:
  ``attributes['observation_type']`` takes 50 ms where ``observation_type`` takes
  2 s. A WHERE on the alias of a computed column finds nothing.
* ``(project_id, trace_id, span_id)`` names a span. A span id can be in two
  traces of a project, and a trace id in two projects.
* Only the newest version of a span exists. An older one cannot be read back.
"""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.client import TrajectDbClient, get_trajectdb_client
from tracer.services.trajectdb.writers.adapter import (
    GUARDED_COLUMNS,
    epoch_ns,
    extract_environment,
    extract_release,
)
from tracer.services.trajectdb.writers.tags import (
    ENTITY_SPAN,
    build_saved_tags_query,
    saved_tags_from_rows,
    tag_names,
    tags_to_text,
)
from tracer.utils.skill_files_read import (
    nonspan_attributes,
    stored_events,
    stored_file_attributes,
)

NIL_UUID = "00000000-0000-0000-0000-000000000000"
ROOT_SQL = "parent_span_id IS NULL"
CHILD_SQL = "parent_span_id IS NOT NULL"
LIVE_SQL = "is_deleted = 0"

SESSION_REMAP = "trace_session_id_remap"
USER_REMAP = "end_user_id_remap"
_REMAP_TABLES = frozenset({SESSION_REMAP, USER_REMAP})

# Ids bound into one statement, by what the statement reads of a span.
_INDEX_BATCH = 2000
_LIGHT_BATCH = 1000
_HEAVY_BATCH = 200
# A statement takes at most 32 SELECTs, and each finds its trace by the index.
# Past this many traces one walk of the project is the cheaper way.
_MAX_BRANCHES = 32
_MAX_TRACES_BY_INDEX = 5000
_SAVED_TAGS_BATCH = 2500

# A trace starts before it arrives. The scan sweep looks this far back for the
# start of a trace that arrived late.
_CANDIDATE_START_FLOOR = timedelta(days=7)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


# -- rows ----------------------------------------------------------------------


@dataclass(frozen=True)
class TrajectDbSpan:
    """One span. ``input`` to ``attributes_extra`` are text as stored: JSON for
    everything but a plain-text input or output."""

    id: str
    project_id: str
    trace_id: str
    parent_span_id: str
    name: str
    observation_type: str
    operation_name: str

    start_time: datetime
    end_time: datetime | None
    latency_ms: int

    model: str
    provider: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost: float | None  # None: the price is unknown, which is not a zero

    status: str
    status_message: str

    org_id: str | None
    project_version_id: str | None
    end_user_id: str | None
    trace_session_id: str | None
    prompt_version_id: str | None
    prompt_label_id: str | None
    custom_eval_config_id: str | None

    input: str
    output: str
    tags: str
    span_events: str
    metadata: str
    resource_attrs: str
    attributes_extra: str

    attrs_string: dict[str, str] = field(default_factory=dict)
    attrs_number: dict[str, float] = field(default_factory=dict)
    attrs_bool: dict[str, int] = field(default_factory=dict)

    llm_request_model: str = ""
    llm_response_model: str = ""
    embedding_model: str = ""
    streaming: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None

    eval_status: str = ""
    semconv_source: str = ""
    is_deleted: int = 0
    trace_name: str = ""
    # When the row was written, not when the span ran.
    created_at: datetime | None = None

    @property
    def pk(self) -> str:
        return self.id


@dataclass(frozen=True)
class SpanScope:
    """What a permission check needs of a span."""

    project_id: str | None
    trace_id: str | None


@dataclass(frozen=True)
class SpanScalarMetrics:
    """A span's numbers and names, read without its content."""

    id: str
    trace_id: str
    parent_span_id: str
    latency_ms: int
    cost: float | None
    total_tokens: int
    name: str = ""
    observation_type: str = ""
    status: str = ""
    status_message: str = ""
    model: str = ""
    start_time: datetime | None = None
    end_time: datetime | None = None


@dataclass(frozen=True)
class BoundedSpanList:
    """A capped read: at most the cap in ``spans``, all matching in ``total``."""

    spans: list[TrajectDbSpan]
    total: int

    @property
    def truncated(self) -> bool:
        return self.total > len(self.spans)

    def __len__(self) -> int:
        return len(self.spans)


@dataclass(frozen=True)
class TraceUnit:
    """A trace's root: its type, its session (the survivor of a merged one) and
    its start."""

    observation_type: str
    session_id: str | None
    start_time: datetime


@dataclass(frozen=True)
class SessionRootId:
    """A root of a session, as ids. ``trace_session_id`` is the id asked for."""

    trace_session_id: str
    trace_id: str
    id: str
    start_time: datetime


@dataclass(frozen=True)
class SpanUsage:
    """What a session or a trace used, as the Observe lists count it. ``cost``
    is None when a billable span has no known price."""

    cost: float | None
    tokens: int
    failed_traces: int


class UnscopedSpanReadError(ValueError):
    """A read that can return span content was called without a tenant scope.

    A trace, session, parent or span id is not unique across tenants: a replay,
    a re-import or a shared provider account writes one id into several projects.
    """


class ConflictingSpanOwnerError(ValueError):
    """A read for a verified organization found a span of another one."""


# -- decoding ------------------------------------------------------------------

_COST_KIND = "attrs_string['fi.cost.kind']"
_CONTRIBUTION = "attrs_string['fi.usage.contribution']"
_REPORTED_TOTAL = "attributes['gen_ai.usage.total_tokens']"
_NO_ID = (None, "", "NULL", NIL_UUID)

# The server keeps an added column, and what ``writers.adapter`` guards, among
# the span's attributes as well. These are not attributes of the sender.
COLUMNS_AMONG_ATTRIBUTES = frozenset(GUARDED_COLUMNS) | {
    "_version",
    "attributes_extra",
    "cost_unknown",
    "custom_eval_config_id",
    "environment",
    "eval_status",
    "ingested_at_ns",
    "is_deleted",
    "metadata",
    "observation_type",
    "org_id",
    "project_version_id",
    "prompt_label_id",
    "release",
    "resource_attrs",
    "semconv_source",
    "service_name",
}
# The name ``query_builders.trace_view_helpers`` imports.
_COLUMNS_AMONG_ATTRIBUTES = COLUMNS_AMONG_ATTRIBUTES


def text(value: Any) -> str:
    return value if isinstance(value, str) else "" if value is None else str(value)


def optional_id(value: Any) -> str | None:
    return None if value in _NO_ID else str(value)


def from_ns(value: Any) -> datetime | None:
    """Epoch nanoseconds, or the text of a stored time, as aware UTC."""
    if value in (None, "", 0):
        return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    return _EPOCH + timedelta(microseconds=int(value) // 1000)


def to_ns(value: datetime) -> int:
    """A naive time is UTC."""
    return epoch_ns(value.replace(tzinfo=UTC) if value.tzinfo is None else value)


def json_text(value: Any, empty: str) -> str:
    if value is None or value == "":
        return empty
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


@dataclass(frozen=True)
class TypedAttributes:
    strings: dict[str, str]
    numbers: dict[str, float]
    booleans: dict[str, int]
    prompt_label_id: str | None = None


def typed_attributes(
    attributes: Any, *, resource_attrs: Any = None
) -> TypedAttributes:
    """The sender's scalar attributes from the stored ``attributes`` map.

    The columns the server keeps among them are left out. ``environment`` and
    ``release`` are such columns too, but also names a sender uses: one stays
    when no other attribute explains the column's value.

    TrajectDB 1.14.2 also copies the top-level keys of ``metadata`` and
    ``resource_attrs`` in here. They stay: a key both sides sent cannot be told
    from a copy, and dropping a sender's attribute would break what maps it.

    A list or an object is not in the result; ``writers.adapter`` stores those
    in ``attributes_extra``.
    """
    stored = attributes if isinstance(attributes, Mapping) else {}
    strings: dict[str, str] = {}
    numbers: dict[str, float] = {}
    booleans: dict[str, int] = {}

    def put(key: str, value: Any) -> None:
        if isinstance(value, bool):
            booleans[key] = int(value)
        elif isinstance(value, (int, float)):
            numbers[key] = float(value)
        elif isinstance(value, str):
            strings[key] = value

    for key, value in stored.items():
        if key not in COLUMNS_AMONG_ATTRIBUTES:
            put(key, value)
    resource = _json_or(resource_attrs, {})
    for key, extract, none in (
        ("environment", extract_environment, "default"),
        ("release", extract_release, ""),
    ):
        value = stored.get(key)
        if value and value != none and extract(strings, resource) != value:
            put(key, value)
    return TypedAttributes(
        strings, numbers, booleans, optional_id(stored.get("prompt_label_id"))
    )


class _Row:
    """One result row by SQL expression, its attributes split only once."""

    __slots__ = ("_typed", "raw")

    def __init__(self, raw: dict[str, Any]) -> None:
        self.raw = raw
        self._typed: TypedAttributes | None = None

    def __getitem__(self, sql: str) -> Any:
        return self.raw[sql]

    @property
    def typed(self) -> TypedAttributes:
        if self._typed is None:
            self._typed = typed_attributes(
                self.raw["attributes"], resource_attrs=self.raw.get("resource_attrs")
            )
        return self._typed


def _column(sql: str, decode: Callable[[Any], Any]):
    return (sql,), lambda row: decode(row[sql])


def _added(name: str, decode: Callable[[Any], Any]):
    """A column of ``schema/001``, read where it is narrow."""
    return _column(f"attributes['{name}']", decode)


def _count(value: Any) -> int:
    return int(value or 0)


def _total_tokens(row: _Row) -> int:
    """The span's total. The server stores input + output, so a total sent
    without them is left only in the attribute the sender gave it in."""
    stored = _count(row["total_tokens"])
    if stored or row[_CONTRIBUTION] == "none":
        return stored
    try:
        reported = float(row[_REPORTED_TOTAL] or 0)
    except (TypeError, ValueError):
        return 0
    return int(reported) if 0 < reported < 2**63 else 0


def _optional_number(key: str, kind: type) -> Callable[[_Row], Any]:
    def decode(row: _Row) -> Any:
        value = row.typed.numbers.get(key)
        return None if value is None else kind(value)

    return decode


_ATTRIBUTES = ("attributes", "resource_attrs")

# Field of ``TrajectDbSpan`` -> (SQL it needs, how to decode it).
_FIELDS: dict[str, tuple[tuple[str, ...], Callable[[_Row], Any]]] = {
    "id": _column("span_id", text),
    "project_id": _column("project_id", text),
    "trace_id": _column("trace_id", text),
    "parent_span_id": _column("parent_span_id", text),
    "name": _column("name", text),
    "observation_type": _added("observation_type", text),
    "operation_name": _column("operation_name", text),
    "start_time": _column("start_ns", from_ns),
    "end_time": _column("end_ns", from_ns),
    "latency_ms": _column("duration_ms", _count),
    "model": _column("model", text),
    "provider": _column("provider", text),
    "prompt_tokens": _column("input_tokens", _count),
    "completion_tokens": _column("output_tokens", _count),
    "total_tokens": (("total_tokens", _REPORTED_TOTAL, _CONTRIBUTION), _total_tokens),
    # A span whose usage counts elsewhere adds a known nothing: its price is 0,
    # as on the trace page, and only the price of a span that counts is unknown.
    "cost": (
        ("cost_usd", _COST_KIND, _CONTRIBUTION),
        lambda row: (
            None
            if row[_COST_KIND] == "unknown" and row[_CONTRIBUTION] != "none"
            else float(row["cost_usd"] or 0.0)
        ),
    ),
    "status": _column("status", text),
    "status_message": _column("status_message", text),
    "org_id": _added("org_id", optional_id),
    "project_version_id": _added("project_version_id", optional_id),
    "end_user_id": _column("end_user_id", optional_id),
    "trace_session_id": _column("trace_session_id", optional_id),
    "prompt_version_id": _added("prompt_version", optional_id),
    "prompt_label_id": (_ATTRIBUTES, lambda row: row.typed.prompt_label_id),
    "custom_eval_config_id": _added("custom_eval_config_id", optional_id),
    "input": _column("input", text),
    "output": _column("output", text),
    "tags": _column("tags", lambda value: json_text(value, "[]")),
    "span_events": _column("events", lambda value: json_text(value, "[]")),
    "metadata": _column("metadata", lambda value: json_text(value, "{}")),
    "resource_attrs": _column("resource_attrs", lambda value: json_text(value, "{}")),
    "attributes_extra": _column(
        "attributes_extra", lambda value: json_text(value, "{}")
    ),
    "attrs_string": (_ATTRIBUTES, lambda row: row.typed.strings),
    "attrs_number": (_ATTRIBUTES, lambda row: row.typed.numbers),
    "attrs_bool": (_ATTRIBUTES, lambda row: row.typed.booleans),
    "llm_request_model": (
        _ATTRIBUTES,
        lambda row: row.typed.strings.get("gen_ai.request.model", ""),
    ),
    "llm_response_model": (
        _ATTRIBUTES,
        lambda row: row.typed.strings.get("gen_ai.response.model", ""),
    ),
    "embedding_model": (
        _ATTRIBUTES,
        lambda row: row.typed.strings.get("llm.embedding.model", ""),
    ),
    "streaming": (_ATTRIBUTES, lambda row: row.typed.booleans.get("streaming")),
    "temperature": (_ATTRIBUTES, _optional_number("gen_ai.request.temperature", float)),
    "top_p": (_ATTRIBUTES, _optional_number("gen_ai.request.top_p", float)),
    "max_tokens": (_ATTRIBUTES, _optional_number("gen_ai.request.max_tokens", int)),
    "eval_status": _added("eval_status", text),
    "semconv_source": _added("semconv_source", text),
    "is_deleted": _column("is_deleted", _count),
    "trace_name": _added("trace_name", text),
    "created_at": _added("ingested_at_ns", from_ns),
    # Not fields of ``TrajectDbSpan``; for the reads of this package.
    "kind": _column("kind", text),
    "service_name": _added("service_name", text),
    "version_ns": _added("_version", _count),
    "operation": _column("attrs_string['gen_ai.operation.name']", text),
    "contribution": _column("attrs_string['fi.usage.contribution']", text),
    "usage_scope": _column("attrs_string['fi.usage.scope']", text),
}
SPAN_FIELDS: tuple[str, ...] = tuple(TrajectDbSpan.__dataclass_fields__)
# The fields a read with ``include_heavy=False`` leaves empty.
_HEAVY_FIELDS = frozenset({"span_events", "resource_attrs", "attributes_extra"})
LEAN_FIELDS: tuple[str, ...] = tuple(f for f in SPAN_FIELDS if f not in _HEAVY_FIELDS)
_CONTENT_FIELDS = _HEAVY_FIELDS | {
    "input",
    "output",
    "metadata",
    "attrs_string",
    "attrs_number",
    "attrs_bool",
}
# Fields TrajectDB returns from narrow columns, also next to a list of trace
# ids. Any other field makes it read each span whole.
_NARROW_FIELDS = frozenset(
    {
        "id",
        "project_id",
        "trace_id",
        "name",
        "start_time",
        "end_time",
        "latency_ms",
        "model",
        "provider",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cost",
        "status",
        "end_user_id",
        "trace_session_id",
        "observation_type",
        "org_id",
        "project_version_id",
        "prompt_version_id",
        "custom_eval_config_id",
        "eval_status",
        "semconv_source",
        "trace_name",
        "created_at",
        "kind",
        "operation",
        "contribution",
        "usage_scope",
        "service_name",
        "version_ns",
    }
)
_IDENTITY = ("project_id", "trace_id", "id", "start_time")

TYPE_SQL = "attributes['observation_type']"
ARRIVED_SQL = "attributes['ingested_at_ns']"
VERSION_SQL = "attributes['_version']"

# ``kind`` as the server derives it from ``observation_type``. A read by type
# tests both: ``kind`` skips whole blocks, and the type is exact.
_KIND_OF_TYPE = {
    "llm": "LLM",
    "tool": "TOOL",
    "agent": "AGENT",
    "chain": "CHAIN",
    "retriever": "RETRIEVER",
    "embedding": "EMBEDDING",
    "guardrail": "GUARDRAIL",
    "evaluator": "EVALUATOR",
}


def decode_rows(fields: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[dict]:
    """The rows of ``SELECT {select_sql(fields)}``, by field."""
    expressions = _expressions(fields)
    decoders = [(name, _FIELDS[name][1]) for name in fields]
    out = []
    for values in rows:
        row = _Row(dict(zip(expressions, values, strict=True)))
        out.append({name: decode(row) for name, decode in decoders})
    return out


def _expressions(fields: Sequence[str]) -> list[str]:
    unknown = [name for name in fields if name not in _FIELDS]
    if unknown:
        raise ValueError(f"unknown span column(s): {', '.join(unknown)}")
    return list(dict.fromkeys(sql for name in fields for sql in _FIELDS[name][0]))


def select_sql(fields: Sequence[str]) -> str:
    if not fields:
        raise ValueError("columns must name at least one span column")
    return ", ".join(_expressions(fields))


def to_span(row: Mapping[str, Any]) -> TrajectDbSpan:
    """A span from a decoded row; a heavy field that was not read is ``""``."""
    return TrajectDbSpan(
        **{name: row[name] if name in row else "" for name in SPAN_FIELDS}
    )


# -- scope and filters -----------------------------------------------------------


@dataclass(frozen=True)
class SpanReadScope:
    """The projects and the organization a read is limited to."""

    project_ids: tuple[str, ...] | None = None
    org_id: str | None = None

    @classmethod
    def of(
        cls,
        *,
        project_id: Any = None,
        project_ids: Iterable[Any] | None = None,
        org_id: Any = None,
    ) -> SpanReadScope:
        listed = (
            None
            if project_ids is None
            else tuple(dict.fromkeys(str(value) for value in project_ids))
        )
        if project_id:
            own = str(project_id)
            listed = (own,) if listed is None or own in listed else ()
        return cls(listed, str(org_id) if org_id else None)

    @property
    def empty(self) -> bool:
        """An empty project list is a scope that holds nothing."""
        return self.project_ids is not None and not self.project_ids

    def require(self, method: str) -> None:
        if self.project_ids is None and self.org_id is None:
            raise UnscopedSpanReadError(
                f"{method} needs project_id, project_ids or org_id: the same "
                "trace, session or span id can exist in more than one project"
            )

    def where(self, params: dict[str, Any]) -> list[str]:
        predicates = []
        if self.project_ids is not None:
            if len(self.project_ids) == 1:
                params["scope_project"] = self.project_ids[0]
                predicates.append("project_id = {scope_project:String}")
            else:
                params["scope_projects"] = list(self.project_ids)
                predicates.append("project_id IN {scope_projects:Array(String)}")
        if self.org_id is not None:
            params["scope_org"] = self.org_id
            predicates.append("attributes['org_id'] = {scope_org:String}")
        return predicates


def _as_uuid(value: Any) -> str | None:
    try:
        return str(uuid.UUID(str(value).strip()))
    except ValueError:
        return None


def _unique(values: Iterable[Any] | None) -> list[str]:
    return list(dict.fromkeys(str(value) for value in values or () if value))


def _listed(value: Any) -> list[str]:
    values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
    return [str(item) for item in values if item]


def batches(values: Sequence[Any], size: int) -> Iterator[list[Any]]:
    for start in range(0, len(values), size):
        yield list(values[start : start + size])


def _by_start(row: Mapping[str, Any]) -> tuple[datetime, str]:
    return row["start_time"] or _EPOCH, row["id"]


def _in_trace_order(row: Mapping[str, Any]) -> tuple[str, datetime, str]:
    return (row["trace_id"], *_by_start(row))


def _type_filter(types: Any, params: dict[str, Any]) -> list[str]:
    """``observation_type`` equal to one of ``types``, exactly as stored."""
    wanted = _listed(types)
    params["span_types"] = wanted
    predicates = [f"{TYPE_SQL} IN {{span_types:Array(String)}}"]
    kinds = {_KIND_OF_TYPE.get(kind) for kind in wanted}
    if wanted and None not in kinds:
        params["span_kinds"] = sorted(kinds)
        predicates.insert(0, "kind IN {span_kinds:Array(String)}")
    return predicates


# An unknown price of a request that was made. A summary span and an activity
# without tokens add no charge of their own.
UNKNOWN_COST_SQL = (
    f"({_COST_KIND} = 'unknown' "
    "AND (attrs_string['fi.usage.contribution'] IS NULL "
    "OR attrs_string['fi.usage.contribution'] != 'none') "
    "AND (total_tokens > 0 OR input_tokens > 0 OR output_tokens > 0 "
    "OR kind = 'LLM' OR attrs_string['fi.usage.scope'] = 'turn'))"
)
_COST_COLUMNS = f"countIf({UNKNOWN_COST_SQL}), sum(cost_usd)"

# The totals senders gave without an input and an output (``_total_tokens``). As
# a ``sumIf`` over the bare attribute it is as fast as the column, and text that
# is no number adds nothing. Any function around the attribute reads whole spans.
REPORTED_TOKENS_SUM = (
    f"ifNull(sumIf({_REPORTED_TOTAL}, total_tokens = 0 AND "
    f"({_CONTRIBUTION} IS NULL OR {_CONTRIBUTION} != 'none')), 0)"
)
TOTAL_TOKENS_SUM = f"sum(total_tokens) + {REPORTED_TOKENS_SUM}"


def _complete_cost(unknown: Any, cost: Any) -> float | None:
    """A sum with an unknown part is not a price."""
    return None if unknown else float(cost or 0.0)


_BUCKETS = {
    "hour": "toStartOfHour(start_time)",
    "day": "toStartOfDay(start_time)",
    "week": "toMonday(start_time)",
    "month": "toStartOfMonth(start_time)",
}

_USAGE_SUMMARY_NAME = "pydantic_ai.agent.run"


class TrajectDbSpanReader:
    """Reads of the ``spans`` table. Thread-safe; holds no connection of its own.

    ``deadline`` bounds every statement of the reader, and ``timeout_ms`` each
    one alone.
    """

    def __init__(
        self,
        client: TrajectDbClient | None = None,
        *,
        deadline: ReadDeadline | None = None,
        timeout_ms: int | None = None,
    ) -> None:
        self._client = client or get_trajectdb_client("reader")
        self.deadline = deadline
        self.timeout_ms = timeout_ms

    def close(self) -> None:
        """The client is shared by the process, so there is nothing to close."""

    def __enter__(self) -> TrajectDbSpanReader:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- statements --------------------------------------------------------------

    def query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        deadline: ReadDeadline | None = None,
    ) -> list[tuple[Any, ...]]:
        """The rows of one read-only statement, positional."""
        return self._client.query(
            sql,
            params,
            deadline=deadline or self.deadline,
            timeout_seconds=None if self.timeout_ms is None else self.timeout_ms / 1000,
        ).rows

    def stream_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        batch_size: int = 10_000,
    ) -> Iterator[list[str]]:
        """The first column of a statement as text, ``batch_size`` at a time.

        The server sends one whole answer, so page a large read by key with a
        LIMIT; this only cuts it up.
        """
        rows = self.query(sql, params)
        for batch in batches(rows, batch_size):
            yield [str(row[0]) for row in batch]

    def rows(
        self,
        fields: Sequence[str],
        where: Iterable[str],
        params: Mapping[str, Any],
        *,
        tail: str = "",
        deadline: ReadDeadline | None = None,
    ) -> list[dict[str, Any]]:
        sql = (
            f"SELECT {select_sql(fields)} FROM spans "  # noqa: S608 - fixed SQL
            f"WHERE {' AND '.join([*where, LIVE_SQL])} {tail}"
        )
        return decode_rows(fields, self.query(sql, params, deadline=deadline))

    def index(
        self,
        scope: SpanReadScope,
        column: str,
        ids: Sequence[str],
        *,
        fields: Iterable[str] = (),
        where: Iterable[str] = (),
        params: Mapping[str, Any] | None = None,
        deadline: ReadDeadline | None = None,
    ) -> list[dict[str, Any]]:
        """The spans whose ``column`` is one of ``ids``, narrow fields only and
        in no order."""
        wanted = list(dict.fromkeys([*_IDENTITY, *fields]))
        assert _NARROW_FIELDS.issuperset(wanted), wanted
        found: list[dict[str, Any]] = []
        if column == "trace_id" and len(ids) <= _MAX_BRANCHES:
            bound = dict(params or {})
            own = [*scope.where(bound), *where, LIVE_SQL]
            branches = []
            for number, trace_id in enumerate(ids):
                bound[f"trace_{number}"] = trace_id
                branches.append(
                    f"SELECT {select_sql(wanted)} FROM spans WHERE "
                    + " AND ".join([f"trace_id = {{trace_{number}:String}}", *own])
                )
            if branches:
                rows = self.query(" UNION ALL ".join(branches), bound, deadline=deadline)
                found = decode_rows(wanted, rows)
            return found
        for batch in batches(ids, _INDEX_BATCH):
            bound = {**(params or {}), "ids": batch}
            predicates = [
                *scope.where(bound),
                f"{column} IN {{ids:Array(String)}}",
                *where,
            ]
            found.extend(self.rows(wanted, predicates, bound, deadline=deadline))
        return found

    def _by_identity(
        self,
        scope: SpanReadScope,
        identities: Iterable[Mapping[str, Any]],
        select: str,
        *,
        size: int,
        where: Iterable[str] = (),
        params: Mapping[str, Any] | None = None,
        deadline: ReadDeadline | None = None,
    ) -> Iterator[tuple[Any, ...]]:
        """The rows of ``select`` for the spans ``identities`` name that also
        match ``where``, in no order. The first three columns of ``select`` are
        the span's project, trace and id."""
        wanted: dict[str, set[str]] = {}
        projects: dict[tuple[str, str], set[str]] = {}
        for row in identities:
            wanted.setdefault(row["trace_id"], set()).add(row["id"])
            projects.setdefault((row["trace_id"], row["id"]), set()).add(
                row["project_id"]
            )
        filters = [*where, LIVE_SQL]
        statements: list[tuple[str, dict[str, Any]]] = []
        if len(wanted) <= _MAX_TRACES_BY_INDEX:
            for group in _packed(wanted, size):
                bound = dict(params or {})
                own = scope.where(bound)
                branches = []
                for number, (trace_id, span_ids) in enumerate(group):
                    bound[f"trace_{number}"] = trace_id
                    bound[f"spans_{number}"] = span_ids
                    branches.append(
                        f"SELECT {select} FROM spans WHERE "
                        + " AND ".join(
                            [
                                *own,
                                f"trace_id = {{trace_{number}:String}}",
                                f"span_id IN {{spans_{number}:Array(String)}}",
                                *filters,
                            ]
                        )
                    )
                statements.append((" UNION ALL ".join(branches), bound))
        else:
            for batch in batches(sorted(set().union(*wanted.values())), size):
                bound = {**(params or {}), "ids": batch}
                predicates = [*scope.where(bound), "span_id IN {ids:Array(String)}"]
                statements.append(
                    (
                        f"SELECT {select} FROM spans WHERE "
                        + " AND ".join([*predicates, *filters]),
                        bound,
                    )
                )
        for sql, bound in statements:
            for values in self.query(sql, bound, deadline=deadline):
                if values[0] in projects.get((values[1], values[2]), ()):
                    yield values

    def load(
        self,
        scope: SpanReadScope,
        identities: Sequence[Mapping[str, Any]],
        fields: Sequence[str],
        *,
        where: Iterable[str] = (),
        params: Mapping[str, Any] | None = None,
        deadline: ReadDeadline | None = None,
    ) -> list[dict[str, Any]]:
        """``fields`` of the spans ``identities`` name that also match
        ``where``, in no order."""
        read = list(dict.fromkeys(["project_id", "trace_id", "id", *_IDENTITY, *fields]))
        rows = self._by_identity(
            scope,
            identities,
            select_sql(read),
            size=_HEAVY_BATCH if _CONTENT_FIELDS.intersection(fields) else _LIGHT_BATCH,
            where=where,
            params=params,
            deadline=deadline,
        )
        return decode_rows(read, rows)

    def by_traces(
        self,
        scope: SpanReadScope,
        trace_ids: Iterable[Any],
        fields: Sequence[str],
        *,
        where: Sequence[str] = (),
        params: Mapping[str, Any] | None = None,
        deadline: ReadDeadline | None = None,
    ) -> list[dict[str, Any]]:
        """``fields`` of the spans of these traces that match ``where``, ordered
        by trace, start and id."""
        ids = _unique(trace_ids)
        if not ids or scope.empty:
            return []
        read = list(dict.fromkeys([*fields, *_IDENTITY]))
        if len(ids) == 1:
            bound = {**(params or {}), "trace_id": ids[0]}
            predicates = [*scope.where(bound), "trace_id = {trace_id:String}", *where]
            rows = self.rows(read, predicates, bound, deadline=deadline)
        elif not where and _NARROW_FIELDS.issuperset(read):
            rows = self.index(scope, "trace_id", ids, fields=read, deadline=deadline)
        else:
            rows = self.load(
                scope,
                self.index(scope, "trace_id", ids, deadline=deadline),
                fields,
                where=where,
                params=params,
                deadline=deadline,
            )
        rows.sort(key=_in_trace_order)
        return rows

    def first_roots(
        self,
        scope: SpanReadScope,
        trace_ids: Iterable[Any],
        fields: Sequence[str] = (),
        *,
        where: Sequence[str] = (),
        params: Mapping[str, Any] | None = None,
        deadline: ReadDeadline | None = None,
    ) -> dict[str, dict[str, Any]]:
        """``{trace_id: its earliest root that matches where}``.

        A trace's earliest span is nearly always its root, so that one is read
        first, and the other spans only where it is not.
        """
        ids = _unique(trace_ids)
        if not ids or scope.empty:
            return {}
        by_trace: dict[str, list[dict[str, Any]]] = {}
        for row in self.index(scope, "trace_id", ids, deadline=deadline):
            by_trace.setdefault(row["trace_id"], []).append(row)
        first = [min(rows, key=_by_start) for rows in by_trace.values()]
        predicates = [ROOT_SQL, *where]
        found = {
            row["trace_id"]: row
            for row in self.load(
                scope, first, fields, where=predicates, params=params, deadline=deadline
            )
        }
        rest = [
            row
            for trace_id, rows in by_trace.items()
            if trace_id not in found
            for row in rows
        ]
        if rest:
            roots = self.load(
                scope, rest, fields, where=predicates, params=params, deadline=deadline
            )
            for row in sorted(roots, key=_by_start):
                found.setdefault(row["trace_id"], row)
        return found

    # -- saved tags ----------------------------------------------------------------

    def saved_span_tags(
        self, ids_by_project: Mapping[str, Iterable[str]]
    ) -> dict[tuple[str, str], list[str | dict[str, str]]]:
        """``{(project_id, span_id): tags}`` for the spans whose tags were edited
        in the app. An edit that cleared them is ``[]``."""
        saved: dict[tuple[str, str], list[str | dict[str, str]]] = {}
        for project_id, span_ids in ids_by_project.items():
            for batch in batches(_unique(span_ids), _SAVED_TAGS_BATCH):
                sql, params = build_saved_tags_query(
                    project_id=project_id, entity_type=ENTITY_SPAN, entity_ids=batch
                )
                for span_id, tags in saved_tags_from_rows(
                    self.query(sql, params)
                ).items():
                    saved[(str(project_id), span_id)] = tags
        return saved

    def with_saved_tags(
        self, rows: list[dict[str, Any]], *, names_only: bool = False
    ) -> list[dict[str, Any]]:
        """``rows`` with edited tags in place of the ingested ones.
        ``names_only`` writes names, for exports."""
        by_project: dict[str, list[str]] = {}
        for row in rows:
            by_project.setdefault(row["project_id"], []).append(row["id"])
        saved = self.saved_span_tags(by_project) if by_project else {}
        for row in rows:
            tags = saved.get((row["project_id"], row["id"]))
            if tags is not None:
                row["tags"] = tags_to_text(tag_names(tags) if names_only else tags)
        return rows

    def _spans(self, rows: list[dict[str, Any]]) -> list[TrajectDbSpan]:
        return [to_span(row) for row in self.with_saved_tags(rows)]

    # -- merged sessions and users ---------------------------------------------------

    def remap_groups(self, remap_table: str, ids: Iterable[Any]) -> dict[str, str]:
        """``{raw id: survivor}`` for every id of a group that ``ids`` touch.

        The remap tables come from the ClickHouse migration: one user or session
        stored under several old ids and one new one. An id in no group is its
        own survivor and is left out.
        """
        if remap_table not in _REMAP_TABLES:
            raise ValueError(f"not a remap table: {remap_table!r}")
        groups: dict[str, str] = {}
        for batch in batches(
            sorted({found for value in ids if (found := _as_uuid(value))}), _INDEX_BATCH
        ):
            touched: set[str] = set()
            for column in ("old_id", "new_id"):
                rows = self.query(
                    f"SELECT DISTINCT new_id FROM {remap_table} "  # noqa: S608
                    f"WHERE {column} IN {{ids:Array(String)}}",
                    {"ids": batch},
                )
                touched.update(str(row[0]) for row in rows)
            if not touched:
                continue
            members: dict[str, set[str]] = {}
            for old_id, new_id in self.query(
                f"SELECT old_id, new_id FROM {remap_table} "  # noqa: S608
                "WHERE new_id IN {ids:Array(String)}",
                {"ids": sorted(touched)},
            ):
                members.setdefault(str(new_id), set()).add(str(old_id))
            for new_id, old_ids in members.items():
                survivor = min(old_ids)
                for raw in (*old_ids, new_id):
                    groups[raw] = min(groups.get(raw, survivor), survivor)
        return groups

    def resolve_ids(
        self, remap_table: str, ids: Iterable[Any]
    ) -> tuple[dict[str, list[str]], dict[str, str]]:
        """``{survivor: ids asked for that resolve to it}`` and ``{raw id:
        survivor}`` for every raw id whose spans belong to one of them."""
        callers = _unique(ids)
        canonical = {caller: _as_uuid(caller) or caller.strip() for caller in callers}
        groups = self.remap_groups(remap_table, canonical.values())
        askers: dict[str, list[str]] = {}
        for caller, own in canonical.items():
            askers.setdefault(groups.get(own, own), []).append(caller)
        aliases = {raw: kept for raw, kept in groups.items() if kept in askers}
        for survivor in askers:
            aliases.setdefault(survivor, survivor)
        return askers, aliases

    def resolve_session_ids_to_canonical(self, session_ids: Iterable[Any]) -> dict[str, str]:
        """``{id asked for: its survivor}``."""
        ids = _unique(session_ids)
        groups = self.remap_groups(SESSION_REMAP, ids)
        return {value: groups.get(value, value) for value in ids}

    def _resolved(self, rows: list[dict[str, Any]], field_name: str, table: str) -> None:
        groups = self.remap_groups(table, {row[field_name] for row in rows})
        for row in rows:
            row[field_name] = groups.get(row[field_name], row[field_name])

    # -- one span or trace -------------------------------------------------------------

    def get(
        self,
        span_id: str,
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> TrajectDbSpan | None:
        """The span with this id, or None. Of several copies in the scope, the
        one written last."""
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        scope.require("get")
        if scope.empty or not span_id:
            return None
        rows = self.index(scope, "span_id", [str(span_id)], fields=["version_ns"])
        if not rows:
            return None
        newest = max(
            rows,
            key=lambda row: (
                row["version_ns"],
                row["project_id"],
                row["trace_id"],
                row["start_time"] or _EPOCH,
            ),
        )
        spans = self._spans(self.load(scope, [newest], SPAN_FIELDS))
        return spans[0] if spans else None

    def newest_trace_project(
        self, trace_id: str, project_ids: Iterable[str]
    ) -> str | None:
        """The project, of ``project_ids``, that holds the copy of the trace
        written last."""
        return self.newest_trace_projects([trace_id], project_ids).get(str(trace_id))

    def newest_trace_projects(
        self, trace_ids: Iterable[str], project_ids: Iterable[str]
    ) -> dict[str, str]:
        """``newest_trace_project`` for many traces. One that no project holds
        live is absent."""
        scope = SpanReadScope.of(project_ids=project_ids)
        ids = _unique(trace_ids)
        if not ids or scope.empty:
            return {}
        rows = self.index(scope, "trace_id", ids, fields=["version_ns"])
        return self.newest_projects(rows, key="trace_id")

    def newest_span_projects(
        self, span_ids: Iterable[str], project_ids: Iterable[str]
    ) -> dict[str, str]:
        """``{span_id: project}`` of the copy ``get`` returns."""
        scope = SpanReadScope.of(project_ids=project_ids)
        ids = _unique(span_ids)
        if not ids or scope.empty:
            return {}
        rows = self.index(scope, "span_id", ids, fields=["version_ns"])
        return self.newest_projects(rows, key="id")

    @staticmethod
    def newest_projects(rows: list[dict[str, Any]], *, key: str) -> dict[str, str]:
        """``{row[key]: project of the copy written last}`` of index rows with
        ``version_ns``."""
        newest: dict[str, tuple[Any, ...]] = {}
        for row in rows:
            rank = (row["version_ns"], row["project_id"], row["trace_id"])
            newest[row[key]] = max(newest.get(row[key], rank), rank)
        return {wanted: rank[1] for wanted, rank in newest.items()}

    def get_trace_row(self, trace_id: str, *, project_id: str) -> dict | None:
        """The trace's own fields. A trace stored without a row of its own, as a
        migrated one is, has those of its root span. None when the project holds
        neither."""
        if not project_id:
            return None
        keys = {
            "id": "trace_id",
            "project_id": "project_id",
            "project_version_id": "project_version_id",
            "name": "name",
            "session_id": "trace_session_id",
            "external_id": "external_id",
            "tags": "tags",
            "metadata": "metadata",
            "input": "input",
            "output": "output",
            "error": "error",
            "error_analysis_status": "error_analysis_status",
            "created_at": "created_at",
        }
        rows = self.query(
            f"SELECT {', '.join(keys.values())} FROM curated_traces "  # noqa: S608
            "WHERE project_id = {project_id:String} AND trace_id = {trace_id:String} "
            f"AND {LIVE_SQL} LIMIT 1",
            {"project_id": str(project_id), "trace_id": str(trace_id)},
        )
        if not rows:
            return self._trace_row_of_root(str(trace_id), str(project_id))
        row = dict(zip(keys, rows[0], strict=True))
        for key in ("project_version_id", "session_id"):
            row[key] = optional_id(row[key])
        row["created_at"] = from_ns(row["created_at"])
        return row

    def _trace_row_of_root(self, trace_id: str, project_id: str) -> dict | None:
        spans = self.list_by_trace(trace_id, project_id=project_id, include_heavy=False)
        if not spans:
            return None
        root = next((span for span in spans if not span.parent_span_id), spans[0])
        return {
            "id": trace_id,
            "project_id": project_id,
            "project_version_id": root.project_version_id,
            "name": root.trace_name or root.name,
            "session_id": root.trace_session_id,
            "external_id": "",
            "tags": root.tags,
            "metadata": root.metadata,
            "input": root.input,
            "output": root.output,
            "error": "",
            "error_analysis_status": "",
            "created_at": root.start_time,
        }

    # -- the spans of traces -------------------------------------------------------------

    def list_by_trace(
        self,
        trace_id: str,
        *,
        include_heavy: bool = True,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> list[TrajectDbSpan]:
        """The live spans of a trace by start and id. ``include_heavy=False``
        leaves events, resource and overflow attributes empty."""
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        scope.require("list_by_trace")
        rows = self.by_traces(
            scope, [trace_id], SPAN_FIELDS if include_heavy else LEAN_FIELDS
        )
        return self._spans(rows)

    def recent_tool_spans(
        self, trace_id: str, *, project_id: str, limit: int
    ) -> list[TrajectDbSpan]:
        """The latest ``limit`` tool spans of a trace, oldest first."""
        scope = SpanReadScope.of(project_id=project_id)
        scope.require("recent_tool_spans")
        index = self.index(
            scope, "trace_id", [str(trace_id)], where=["kind = 'TOOL'"]
        )
        latest = sorted(index, key=_by_start)[-int(limit) :] if limit > 0 else []
        rows = self.load(scope, latest, SPAN_FIELDS) if latest else []
        return self._spans(sorted(rows, key=_by_start))

    def first_span_by_type(
        self,
        trace_id: str,
        observation_type: str,
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> TrajectDbSpan | None:
        """The earliest span of this type in a trace, whatever the type's case."""
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        scope.require("first_span_by_type")
        if scope.empty:
            return None
        rows = self.by_traces(
            scope,
            [trace_id],
            _IDENTITY,
            where=[f"lower({TYPE_SQL}) = {{span_type:String}}"],
            params={"span_type": observation_type.lower()},
        )
        return self._spans(self.load(scope, rows[:1], LEAN_FIELDS))[0] if rows else None

    def list_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        include_heavy: bool = True,
        include_simulation_mark: bool = False,
        limit: int | None = None,
        child_types: Iterable[str] | None = None,
        limit_per_trace: int | None = None,
    ) -> list[TrajectDbSpan]:
        """The spans of these traces by trace, start and id.

        ``child_types`` keeps child spans of these types, in lower case. The
        limits then keep the earliest, ``limit_per_trace`` of each trace first.
        ``include_simulation_mark`` keeps the simulation mark of the resource
        attributes in a read that is otherwise without them.
        """
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        scope.require("list_by_trace_ids")
        fields = list(SPAN_FIELDS if include_heavy else LEAN_FIELDS)
        marked = include_simulation_mark and not include_heavy
        if marked:
            fields.append("resource_attrs")
        if child_types is None and limit is None and limit_per_trace is None:
            rows = self.by_traces(scope, trace_ids, fields)
        else:
            where, params = [], {}
            if child_types is not None:
                where = [CHILD_SQL, f"lower({TYPE_SQL}) IN {{types:Array(String)}}"]
                params = {"types": list(child_types)}
            index = self.by_traces(
                scope, trace_ids, _IDENTITY, where=where, params=params
            )
            if limit_per_trace is not None:
                index = _first_per_trace(index, int(limit_per_trace))
            if limit is not None:
                index = index[: int(limit)]
            rows = self.load(scope, index, fields) if index else []
            rows.sort(key=_in_trace_order)
        if marked:
            for row in rows:
                row["resource_attrs"] = _simulation_mark_only(row["resource_attrs"])
        return self._spans(rows)

    def scalar_metrics_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> list[SpanScalarMetrics]:
        """The numbers and names of every span of these traces, without content,
        by trace, start and id."""
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        scope.require("scalar_metrics_by_trace_ids")
        fields = tuple(SpanScalarMetrics.__dataclass_fields__)
        return [
            SpanScalarMetrics(**{name: row[name] for name in fields})
            for row in self.by_traces(scope, trace_ids, fields)
        ]

    def roots_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        include_heavy: bool = False,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        org_id: str | None = None,
        dedup_via_limit_by: bool = False,
        cutoff: datetime | None = None,
    ) -> list[TrajectDbSpan]:
        """Every root of these traces, by trace, start and id.

        ``cutoff`` leaves out a root written or changed after that time; the
        version it replaced no longer exists. ``dedup_via_limit_by`` chose
        between two ClickHouse statements and does nothing.
        """
        scope = SpanReadScope.of(
            project_id=project_id, project_ids=project_ids, org_id=org_id
        )
        scope.require("roots_by_trace_ids")
        where, params = [ROOT_SQL], {}
        if cutoff is not None:
            where += [
                f"{ARRIVED_SQL} <= {{cutoff:Int64}}",
                f"{VERSION_SQL} <= {{cutoff:Int64}}",
            ]
            params["cutoff"] = to_ns(cutoff)
        fields = SPAN_FIELDS if include_heavy else LEAN_FIELDS
        rows = self.by_traces(scope, trace_ids, fields, where=where, params=params)
        return self._spans(rows)

    def root_trace_ids_matching(
        self, trace_ids: list[str], needle: str, *, project_id: str | None = None
    ) -> list[str]:
        """The traces whose root's input contains ``needle``, whatever its case:
        the ``input`` column, ``input.value`` or a transcript message."""
        scope = SpanReadScope.of(project_id=project_id)
        scope.require("root_trace_ids_matching")
        if not trace_ids or not needle:
            return []
        folded = needle.casefold()
        rows = self.by_traces(
            scope, trace_ids, ["input", "attrs_string"], where=[ROOT_SQL]
        )
        return list(
            dict.fromkeys(
                row["trace_id"]
                for row in rows
                if any(folded in value.casefold() for value in _root_input_texts(row))
            )
        )

    def list_root_spans_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        include_heavy: bool = True,
        observation_type: str | None = None,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        columns: list[str] | None = None,
    ) -> dict[str, TrajectDbSpan] | dict[str, dict]:
        """``{trace_id: its earliest root}``. With ``columns`` each value is a
        dict of those span fields, with the tags as ingested."""
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        scope.require("list_root_spans_by_trace_ids")
        if columns is not None and "trace_id" not in columns:
            raise ValueError("columns must include 'trace_id' — it keys the result")
        where, params = [], {}
        if observation_type:
            where = _type_filter(observation_type, params)
        fields = _projection(columns, include_heavy)
        found = self.first_roots(scope, trace_ids, fields, where=where, params=params)
        if columns is not None:
            return {tid: _project(row, columns) for tid, row in found.items()}
        spans = self._spans(list(found.values()))
        return {span.trace_id: span for span in spans}

    def trace_spans(
        self,
        trace_ids: list[str],
        *,
        project_id: str | None = None,
        columns: list[str],
        per_trace_limit: int,
    ) -> list[dict[str, Any]]:
        """``columns`` of the earliest ``per_trace_limit`` spans of each trace,
        by trace, start and id, with the tags as ingested."""
        scope = SpanReadScope.of(project_id=project_id)
        scope.require("trace_spans")
        if "trace_id" not in columns:
            raise ValueError("columns must include 'trace_id' — it keys the result")
        index = _first_per_trace(
            self.by_traces(scope, trace_ids, _IDENTITY), int(per_trace_limit)
        )
        rows = self.load(scope, index, _projection(columns, True)) if index else []
        return [_project(row, columns) for row in sorted(rows, key=_in_trace_order)]

    # -- the spans of sessions and users -------------------------------------------------

    def _session_index(
        self,
        scope: SpanReadScope,
        session_ids: Iterable[Any],
        fields: Iterable[str] = (),
    ) -> tuple[list[dict[str, Any]], dict[str, list[str]], dict[str, str]]:
        askers, aliases = self.resolve_ids(SESSION_REMAP, session_ids)
        if not askers or scope.empty:
            return [], askers, aliases
        rows = self.index(
            scope,
            "trace_session_id",
            sorted(aliases),
            fields=["trace_session_id", *fields],
        )
        return rows, askers, aliases

    def list_by_session(
        self,
        session_id: str,
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> list[TrajectDbSpan]:
        """The live spans of a session, and of those merged into it, by start
        and id. Each keeps the session id it is stored with."""
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        scope.require("list_by_session")
        index, _, _ = self._session_index(scope, [session_id])
        rows = self.load(scope, index, SPAN_FIELDS) if index else []
        return self._spans(sorted(rows, key=_by_start))

    def list_by_session_bounded(
        self,
        session_id: str,
        *,
        limit: int,
        io_max_chars: int | None = None,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> BoundedSpanList:
        """At most ``limit`` spans of a session, for an eval's context.

        Past the cap it keeps tool spans, then failed ones, then the other types,
        then model calls, the newest first in each group. ``io_max_chars`` cuts
        input and output. The result is by start and id.
        """
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        scope.require("list_by_session_bounded")
        index, _, _ = self._session_index(scope, [session_id], ("kind", "status"))
        return self._bounded(scope, index, limit, io_max_chars)

    def list_by_trace_bounded(
        self,
        trace_id: str,
        *,
        limit: int,
        io_max_chars: int | None = None,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> BoundedSpanList:
        """``list_by_session_bounded`` for a trace."""
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        scope.require("list_by_trace_bounded")
        if scope.empty:
            return BoundedSpanList([], 0)
        index = self.index(
            scope, "trace_id", [str(trace_id)], fields=("kind", "status")
        )
        return self._bounded(scope, index, limit, io_max_chars)

    def _bounded(
        self,
        scope: SpanReadScope,
        index: list[dict[str, Any]],
        limit: int,
        io_max_chars: int | None,
    ) -> BoundedSpanList:
        def rank(row: Mapping[str, Any]) -> tuple[int, float, str]:
            if row["kind"] == "TOOL":
                group = 0
            elif row["status"].upper() == "ERROR":
                group = 1
            else:
                group = 3 if row["kind"] in ("LLM", "EMBEDDING") else 2
            return group, -(row["start_time"] or _EPOCH).timestamp(), row["id"]

        kept = sorted(index, key=rank)[: max(int(limit), 0)]
        rows = self.load(scope, kept, LEAN_FIELDS) if kept else []
        spans = self._spans(sorted(rows, key=_by_start))
        if io_max_chars is not None:
            cut = max(int(io_max_chars), 1)
            spans = [
                replace(span, input=span.input[:cut], output=span.output[:cut])
                for span in spans
            ]
        return BoundedSpanList(spans=spans, total=len(index))

    def roots_by_session_ids(
        self, session_ids: list[str], *, project_id: str
    ) -> list[TrajectDbSpan]:
        """The roots of every trace in these sessions, by session, start and id.

        A root comes back under every id asked for that resolves to its session,
        and its user as the survivor.
        """
        return self._roots_of(
            "trace_session_id", SESSION_REMAP, session_ids, project_id=project_id
        )

    def roots_by_end_user_ids(
        self,
        end_user_ids: list[str],
        *,
        project_id: str,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[TrajectDbSpan]:
        """``roots_by_session_ids`` for users. ``since`` and ``until`` bound a
        root's start, both included."""
        return self._roots_of(
            "end_user_id",
            USER_REMAP,
            end_user_ids,
            project_id=project_id,
            since=since,
            until=until,
        )

    def _roots_of(
        self,
        column: str,
        remap_table: str,
        ids: Iterable[Any],
        *,
        project_id: str,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[TrajectDbSpan]:
        scope = SpanReadScope.of(project_id=project_id)
        scope.require("roots by session or user")
        askers, aliases = self.resolve_ids(remap_table, ids)
        if not askers:
            return []
        where, params = [], {}
        for name, operator, bound in (("since", ">=", since), ("until", "<=", until)):
            if bound is not None:
                where.append(f"start_ns {operator} {{{name}:Int64}}")
                params[name] = to_ns(bound)
        index = self.index(
            scope, column, sorted(aliases), where=where, params=params
        )
        rows = self.load(scope, index, LEAN_FIELDS, where=[ROOT_SQL]) if index else []
        other, other_table = (
            ("end_user_id", USER_REMAP)
            if column == "trace_session_id"
            else ("trace_session_id", SESSION_REMAP)
        )
        self._resolved(rows, other, other_table)
        out = [
            {**row, column: caller}
            for row in self.with_saved_tags(rows)
            for caller in askers[aliases[row[column]]]
        ]
        out.sort(key=lambda row: (row[column], *_by_start(row)))
        return [to_span(row) for row in out]

    def root_ids_by_session_ids(
        self,
        session_ids: list[str],
        *,
        project_id: str,
        limit: int,
        deadline: ReadDeadline | None = None,
        every: bool = False,
    ) -> list[SessionRootId]:
        """The earliest root of each trace in these sessions, as ids, by session,
        start and id; with ``every``, all roots.

        At most ``limit`` traces (or roots) are returned, so a caller that asks
        for its ceiling plus one learns that a selection is too large.
        """
        scope = SpanReadScope.of(project_id=project_id)
        askers, aliases = self.resolve_ids(SESSION_REMAP, session_ids)
        if not askers or limit <= 0:
            return []
        index = self.index(
            scope,
            "trace_session_id",
            sorted(aliases),
            fields=["trace_session_id"],
            deadline=deadline,
        )
        roots = (
            self.load(
                scope, index, ["trace_session_id"], where=[ROOT_SQL], deadline=deadline
            )
            if index
            else []
        )
        roots.sort(key=_in_trace_order)
        if not every:
            roots = _first_per_trace(roots, 1)
        out = [
            SessionRootId(
                trace_session_id=caller,
                trace_id=row["trace_id"],
                id=row["id"],
                start_time=row["start_time"],
            )
            for row in roots[: int(limit)]
            for caller in askers[aliases[row["trace_session_id"]]]
        ]
        out.sort(key=lambda root: (root.trace_session_id, root.start_time, root.id))
        return out

    def session_trace_ids(self, project_id: str, session_id: str) -> list[str]:
        """The ids of the traces with a live span in this session."""
        return self.session_trace_ids_map(project_id, [session_id]).get(
            str(session_id), []
        )

    def session_trace_ids_map(
        self, project_id: str, session_ids: Iterable[str]
    ) -> dict[str, list[str]]:
        """``session_trace_ids`` for many sessions, by the id asked for."""
        if not project_id:
            return {}
        rows, askers, aliases = self._session_index(
            SpanReadScope.of(project_id=project_id), session_ids
        )
        traces: dict[str, dict[str, None]] = {}
        for row in rows:
            traces.setdefault(aliases[row["trace_session_id"]], {})[row["trace_id"]] = None
        return {
            caller: list(traces.get(survivor, ()))
            for survivor, callers in askers.items()
            for caller in callers
        }

    # -- spans by id -----------------------------------------------------------------------

    def list_by_ids(
        self,
        span_ids: list[str],
        *,
        include_heavy: bool = True,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        org_id: str | None = None,
        dedup_via_limit_by: bool = False,
        columns: list[str] | None = None,
        trace_ids: list[str] | None = None,
        start_window: tuple[datetime, datetime] | None = None,
    ) -> list[TrajectDbSpan] | list[dict]:
        """The spans with these ids, by id.

        ``columns`` returns dicts of those span fields, with the tags as
        ingested. ``trace_ids`` and ``start_window``, by whole hours, narrow the
        read. ``dedup_via_limit_by`` does nothing; see ``roots_by_trace_ids``.
        """
        scope = SpanReadScope.of(
            project_id=project_id, project_ids=project_ids, org_id=org_id
        )
        scope.require("list_by_ids")
        ids = _unique(span_ids)
        fields = _projection(columns, include_heavy)
        if not ids or scope.empty:
            return []
        where, params = [], {}
        if start_window is not None:
            hour = timedelta(hours=1)
            low, high = (
                value.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
                for value in start_window
            )
            where = ["start_ns >= {low:Int64}", "start_ns < {high:Int64}"]
            params = {"low": to_ns(low), "high": to_ns(high + hour)}
        wanted = None if trace_ids is None else {str(value) for value in trace_ids}
        index = [
            row
            for row in self.index(scope, "span_id", ids, where=where, params=params)
            if wanted is None or row["trace_id"] in wanted
        ]
        rows = self.load(scope, index, fields)
        rows.sort(key=lambda row: (row["id"], row["project_id"], row["trace_id"]))
        if columns is not None:
            return [_project(row, columns) for row in rows]
        return self._spans(rows)

    def export_fields_by_ids(
        self,
        span_ids: list[str],
        field_names: set[str],
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        org_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """``{span_id: columns}`` for a dataset export, reading only the columns
        the named fields need. Edited tags come back as names.

        With a project, a span without an organization belongs to that project
        and is read.
        """
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        if not (project_id or org_id or project_ids is not None):
            scope.require("export_fields_by_ids")
        ids = _unique(span_ids)
        if not ids or scope.empty:
            return {}
        columns = _export_columns(field_names)
        where, params = [], {}
        if org_id:
            params["org"] = str(org_id)
            where = [
                "(attributes['org_id'] = {org:String} OR attributes['org_id'] = '' "
                "OR attributes['org_id'] IS NULL)"
                if project_id
                else "attributes['org_id'] = {org:String}"
            ]
        newest: dict[str, dict[str, Any]] = {}
        for row in self.index(
            scope, "span_id", ids, fields=["version_ns"], where=where, params=params
        ):
            held = newest.get(row["id"])
            if held is None or row["version_ns"] > held["version_ns"]:
                newest[row["id"]] = row
        rows = self.load(scope, list(newest.values()), columns)
        if "tags" in columns:
            self.with_saved_tags(rows, names_only=True)
        return {row["id"]: _project(row, ["id", *columns]) for row in rows}

    def scope_by_ids(
        self, span_ids: list[str], *, project_ids: Iterable[str] | None = None
    ) -> dict[str, SpanScope]:
        """``{span_id: SpanScope}``, for permission checks. Without
        ``project_ids`` an id held by several projects maps to any of them."""
        scope = SpanReadScope.of(project_ids=project_ids)
        ids = _unique(span_ids)
        if not ids or scope.empty:
            return {}
        return {
            row["id"]: SpanScope(
                project_id=optional_id(row["project_id"]),
                trace_id=optional_id(row["trace_id"]),
            )
            for row in self.index(scope, "span_id", ids)
        }

    def trace_ids_for_span_ids(
        self,
        span_ids: list[str],
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> dict[str, str]:
        """``{span_id: trace_id}``."""
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        ids = _unique(span_ids)
        if not ids or scope.empty:
            return {}
        return {
            row["id"]: row["trace_id"]
            for row in sorted(self.index(scope, "span_id", ids), key=_in_trace_order)
        }

    def _traces_of_spans(
        self, span_ids: Iterable[str], project_id: str, deadline: ReadDeadline | None
    ) -> dict[str, set[str]]:
        scope = SpanReadScope.of(project_id=project_id)
        scope.require("a read by span id")
        traces: dict[str, set[str]] = {}
        for row in self.index(
            scope, "span_id", _unique(span_ids), deadline=deadline
        ):
            traces.setdefault(row["id"], set()).add(row["trace_id"])
        return traces

    def span_ids_in_several_traces(
        self,
        span_ids: list[str],
        *,
        project_id: str,
        deadline: ReadDeadline | None = None,
    ) -> set[str]:
        """Those of ``span_ids`` that more than one trace of the project holds."""
        traces = self._traces_of_spans(span_ids, project_id, deadline)
        return {span_id for span_id, held in traces.items() if len(held) > 1}

    def sole_live_trace_ids_for_span_ids(
        self, span_ids: list[str], *, project_id: str
    ) -> dict[str, str]:
        """``{span_id: trace_id}`` for each id that exactly one trace holds."""
        traces = self._traces_of_spans(span_ids, project_id, None)
        return {
            span_id: next(iter(held))
            for span_id, held in traces.items()
            if len(held) == 1
        }

    def list_by_parent(
        self,
        parent_span_id: str,
        *,
        limit: int | None = None,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> list[TrajectDbSpan]:
        """The children of a span by start and id."""
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        scope.require("list_by_parent")
        if scope.empty or not parent_span_id:
            return []
        # A child is in its parent's trace, and reading one trace is fast.
        parents = self.index(scope, "span_id", [str(parent_span_id)])
        rows = []
        for parent in parents:
            own = SpanReadScope.of(project_id=parent["project_id"])
            rows += self.by_traces(
                own,
                [parent["trace_id"]],
                SPAN_FIELDS,
                where=["parent_span_id = {parent:String}"],
                params={"parent": str(parent_span_id)},
            )
        rows.sort(key=_by_start)
        return self._spans(rows[: int(limit)] if limit else rows)

    # -- root and trace ids -----------------------------------------------------------------

    def root_ids_by_trace_ids(
        self,
        trace_ids: list[str],
        project_ids: list[str] | None = None,
        *,
        deadline: ReadDeadline | None = None,
    ) -> dict[str, tuple[str, str | None]]:
        """``{trace_id: (id of its earliest root, project_id)}``."""
        scope = SpanReadScope.of(project_ids=project_ids)
        return {
            trace_id: (row["id"], optional_id(row["project_id"]))
            for trace_id, row in self.first_roots(
                scope, trace_ids, _IDENTITY, deadline=deadline
            ).items()
        }

    def all_root_ids_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str | None = None,
        org_id: str | None = None,
        deadline: ReadDeadline | None = None,
    ) -> list[tuple[str, str | None]]:
        """``(span_id, project_id)`` of every root, by trace, start and id."""
        scope = SpanReadScope.of(project_id=project_id, org_id=org_id)
        scope.require("all_root_ids_by_trace_ids")
        return [
            (row["id"], optional_id(row["project_id"]))
            for row in self.by_traces(
                scope, trace_ids, _IDENTITY, where=[ROOT_SQL], deadline=deadline
            )
        ]

    def trace_session_ids_by_trace_ids(
        self, trace_ids: list[str], project_ids: list[str] | None = None
    ) -> dict[str, str | None]:
        """``{trace_id: session of its earliest root}``, the survivor of a merged
        one."""
        scope = SpanReadScope.of(project_ids=project_ids)
        roots = self.first_roots(scope, trace_ids, ["trace_session_id"])
        rows = list(roots.values())
        self._resolved(rows, "trace_session_id", SESSION_REMAP)
        return {row["trace_id"]: row["trace_session_id"] for row in rows}

    def trace_units(
        self, trace_ids: list[str], *, project_id: str
    ) -> dict[str, TraceUnit]:
        """``{trace_id: TraceUnit}``; a trace without a root is absent."""
        scope = SpanReadScope.of(project_id=project_id)
        scope.require("trace_units")
        rows = list(
            self.first_roots(
                scope, trace_ids, ["observation_type", "trace_session_id"]
            ).values()
        )
        self._resolved(rows, "trace_session_id", SESSION_REMAP)
        return {
            row["trace_id"]: TraceUnit(
                observation_type=row["observation_type"],
                session_id=row["trace_session_id"],
                start_time=row["start_time"],
            )
            for row in rows
        }

    def root_ids_by_project(
        self,
        project_id: str,
        *,
        org_id: str | None = None,
        exclude_trace_ids: list[str] | None = None,
        limit: int | None = None,
    ) -> list[str]:
        """The root span ids of a project, by trace, start and id."""
        rows = self._project_roots(
            project_id,
            org_id=org_id,
            exclude=exclude_trace_ids,
            limit=limit,
            order="trace_id, start_ns, span_id",
        )
        return [row["id"] for row in sorted(rows, key=_in_trace_order)]

    def recent_root_trace_ids_by_project(
        self,
        project_id: str,
        *,
        limit: int,
        exclude_trace_ids: list[str] | None = None,
    ) -> list[str]:
        """The project's newest traces by root start, at most ``limit``."""
        found: dict[str, None] = {}
        excluded = _unique(exclude_trace_ids)
        while len(found) < limit:
            rows = self._project_roots(
                project_id,
                exclude=[*excluded, *found],
                limit=limit,
                order="start_ns DESC, span_id",
            )
            if not rows:
                break
            rows.sort(key=lambda row: row["start_time"], reverse=True)
            found.update(dict.fromkeys(row["trace_id"] for row in rows))
            if len(rows) < limit:
                break
        return list(found)[: max(limit, 0)]

    def _project_roots(
        self,
        project_id: str,
        *,
        org_id: str | None = None,
        exclude: Iterable[str] | None = None,
        limit: int | None = None,
        order: str,
    ) -> list[dict[str, Any]]:
        if not project_id or (limit is not None and limit <= 0):
            return []
        params: dict[str, Any] = {}
        where = SpanReadScope.of(project_id=project_id, org_id=org_id).where(params)
        if excluded := _unique(exclude):
            where.append("trace_id NOT IN {exclude:Array(String)}")
            params["exclude"] = excluded
        tail = ""
        if limit is not None:
            tail = f"ORDER BY {order} LIMIT {int(limit)}"
        return self.rows(_IDENTITY, [*where, ROOT_SQL], params, tail=tail)

    def ids_by_project(
        self,
        project_id: str,
        *,
        org_id: str | None = None,
        exclude_ids: list[str] | None = None,
        observation_type: str | None = None,
        project_version_id: str | None = None,
        limit: int | None = None,
    ) -> list[str]:
        """The project's span ids by start and id, each once, at most
        ``limit``."""
        if not project_id or (limit is not None and limit <= 0):
            return []
        excluded = _unique(exclude_ids)
        found: dict[str, None] = {}
        while True:
            params: dict[str, Any] = {}
            where = self._project_filter(
                project_id, params, observation_type, project_version_id, org_id
            )
            if skipped := [*excluded, *found]:
                where.append("span_id NOT IN {exclude:Array(String)}")
                params["exclude"] = skipped
            missing = None if limit is None else int(limit) - len(found)
            tail = (
                ""
                if missing is None
                else f"ORDER BY start_ns, span_id LIMIT {missing}"
            )
            rows = self.rows(_IDENTITY, where, params, tail=tail)
            rows.sort(key=_by_start)
            found.update(dict.fromkeys(row["id"] for row in rows))
            # An id in two traces took two places under the limit: ask again.
            if missing is None or len(rows) < missing or len(found) >= int(limit):
                return list(found)

    @staticmethod
    def _project_filter(
        project_id: str,
        params: dict[str, Any],
        observation_type: str | None,
        project_version_id: str | None,
        org_id: str | None = None,
    ) -> list[str]:
        where = SpanReadScope.of(project_id=project_id, org_id=org_id).where(params)
        if observation_type:
            where += _type_filter(observation_type, params)
        if project_version_id:
            where.append("attributes['project_version_id'] = {version_id:String}")
            params["version_id"] = str(project_version_id)
        return where

    def list_by_project(
        self,
        project_id: str,
        *,
        observation_type: str | None = None,
        project_version_id: str | None = None,
        limit: int | None = None,
    ) -> list[TrajectDbSpan]:
        """The project's spans by start and id."""
        params: dict[str, Any] = {}
        where = self._project_filter(
            project_id, params, observation_type, project_version_id
        )
        tail = f"ORDER BY start_ns, span_id LIMIT {int(limit)}" if limit else ""
        index = self.rows(_IDENTITY, where, params, tail=tail)
        scope = SpanReadScope.of(project_id=project_id)
        rows = self.load(scope, index, SPAN_FIELDS) if index else []
        return self._spans(sorted(rows, key=_by_start))

    def count_by_project(
        self,
        project_id: str,
        *,
        observation_type: str | None = None,
        project_version_id: str | None = None,
    ) -> int:
        params: dict[str, Any] = {}
        where = self._project_filter(
            project_id, params, observation_type, project_version_id
        )
        return self._count(where, params)

    def _count(
        self, where: Iterable[str], params: Mapping[str, Any], what: str = "count()"
    ) -> int:
        where = list(where)
        if not any(part.startswith(("project_id = {", "project_id IN {")) for part in where):
            raise UnscopedSpanReadError("a count of spans needs its project")
        rows = self.query(
            f"SELECT {what} FROM spans "  # noqa: S608 - fixed SQL
            f"WHERE {' AND '.join([*where, LIVE_SQL])}",
            params,
        )
        return int(rows[0][0] or 0) if rows else 0

    def count_by_trace(
        self,
        trace_id: str,
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> int:
        """The live spans of a trace in these projects. Another project can hold
        the same trace id: without a project this raises
        ``UnscopedSpanReadError``."""
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        scope.require("count_by_trace")
        if scope.empty:
            return 0
        params: dict[str, Any] = {"trace_id": str(trace_id)}
        where = [*scope.where(params), "trace_id = {trace_id:String}"]
        return self._count(where, params)

    def exists_for_trace(
        self,
        trace_id: str,
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
    ) -> bool:
        return (
            self.count_by_trace(
                trace_id, project_id=project_id, project_ids=project_ids
            )
            > 0
        )

    def has_root_spans_of_type(self, project_id: str, observation_type: str) -> bool:
        params: dict[str, Any] = {}
        where = self._project_filter(project_id, params, observation_type, None)
        return bool(self.rows(["id"], [*where, ROOT_SQL], params, tail="LIMIT 1"))

    # -- when -------------------------------------------------------------------------------

    def ch_now(self) -> datetime:
        """The server's clock."""
        now = from_ns(self.query("SELECT now64(6, 'UTC')")[0][0])
        assert now is not None
        return now

    def earliest_start(
        self,
        *,
        project_id: str,
        trace_ids: Iterable[str] = (),
        session_ids: Iterable[str] = (),
        deadline: ReadDeadline | None = None,
    ) -> datetime | None:
        """When the first span of these traces, and of these sessions, began."""
        sessions: Iterable[str] = list(session_ids)
        if sessions:
            _, sessions = self.resolve_ids(SESSION_REMAP, sessions)
        found = []
        for column, ids in (("trace_id", trace_ids), ("trace_session_id", sessions)):
            for batch in batches(sorted(set(_unique(ids))), _INDEX_BATCH):
                rows = self.query(
                    f"SELECT count(), min(start_ns) FROM spans "  # noqa: S608
                    "WHERE project_id = {project_id:String} "
                    f"AND {column} IN {{ids:Array(String)}}",
                    {"project_id": str(project_id), "ids": batch},
                    deadline=deadline,
                )
                if rows and rows[0][0]:
                    found.append(from_ns(rows[0][1]))
        return min((at for at in found if at), default=None)

    def first_hour(
        self, *, project_id: str, deadline: ReadDeadline | None = None
    ) -> datetime | None:
        """The hour in which the project's first span began."""
        rows = self.query(
            "SELECT count(), min(start_ns) FROM spans "
            "WHERE project_id = {project_id:String}",
            {"project_id": str(project_id)},
            deadline=deadline,
        )
        if not rows or not rows[0][0]:
            return None
        first = from_ns(rows[0][1])
        return first and first.replace(minute=0, second=0, microsecond=0)

    def source_arrivals_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str,
        version_cutoff: int | None = None,
    ) -> dict[str, datetime]:
        """``{trace_id: when its first span arrived}``.

        ``version_cutoff``, in epoch nanoseconds, leaves out a span changed after
        it; the version it replaced no longer exists.
        """
        scope = SpanReadScope.of(project_id=project_id)
        scope.require("source_arrivals_by_trace_ids")
        where, params = [], {}
        if version_cutoff is not None:
            where = [f"{VERSION_SQL} <= {{cutoff:Int64}}"]
            params = {"cutoff": int(version_cutoff)}
        arrivals: dict[str, datetime] = {}
        for row in self.by_traces(
            scope, trace_ids, ["created_at"], where=where, params=params
        ):
            if at := row["created_at"]:
                arrivals[row["trace_id"]] = min(arrivals.get(row["trace_id"], at), at)
        return arrivals

    def per_trace_root_span_start_times(
        self, trace_ids: list[str], project_ids: list[str] | None = None
    ) -> dict[str, datetime | None]:
        """``{trace_id: start of its earliest root}``, None without a root."""
        scope = SpanReadScope.of(project_ids=project_ids)
        roots = self.first_roots(scope, trace_ids, _IDENTITY)
        return {
            trace_id: roots[str(trace_id)]["start_time"]
            if str(trace_id) in roots
            else None
            for trace_id in trace_ids
        }

    def root_trace_candidates(
        self, project_id: str, lower: datetime, upper: datetime
    ) -> list[tuple[str, datetime]]:
        """``(trace_id, arrival)`` of the traces whose root arrived in
        ``[lower, upper]``, for the scan sweep. Simulated traces are left out.

        A trace that started over seven days before ``lower`` is not found.
        """
        if lower > upper:
            return []
        from tracer.services.simulation_visibility import (
            RESOURCE_MARK_KEY,
            SIMULATION_MARK_KEY,
        )

        # The server copies resource attributes into the span's, so one lookup
        # finds a mark on either.
        marked = " OR ".join(
            f"attrs_string['{key}'] IS NOT NULL"
            for key in (SIMULATION_MARK_KEY, RESOURCE_MARK_KEY)
        )
        params = {
            "scope_project": str(project_id),
            "floor": to_ns(lower - _CANDIDATE_START_FLOOR),
            "lower": to_ns(lower),
            "upper": to_ns(upper),
        }
        window = ["project_id = {scope_project:String}", "start_ns >= {floor:Int64}"]
        roots = self.rows(
            ["trace_id", "created_at"],
            [
                *window,
                ROOT_SQL,
                f"{ARRIVED_SQL} >= {{lower:Int64}}",
                f"{ARRIVED_SQL} <= {{upper:Int64}}",
            ],
            params,
        )
        simulated = {
            row["trace_id"]
            for row in self.rows(["trace_id"], [*window, f"({marked})"], params)
        }
        first: dict[str, datetime] = {}
        for row in roots:
            if row["trace_id"] not in simulated:
                held = first.get(row["trace_id"], row["created_at"])
                first[row["trace_id"]] = min(held, row["created_at"])
        return list(first.items())

    # -- totals of traces -----------------------------------------------------------------------

    def _trace_totals(
        self,
        columns: str,
        trace_ids: Iterable[Any],
        *,
        project_ids: Iterable[Any] | None = None,
        where: Iterable[str] = (),
        grouped: bool = True,
    ) -> list[tuple[Any, ...]]:
        """``trace_id`` and ``columns`` for each trace, or one row of
        ``columns`` for each batch when not ``grouped``."""
        scope = SpanReadScope.of(project_ids=project_ids)
        rows: list[tuple[Any, ...]] = []
        if scope.empty:
            return rows
        for batch in batches(_unique(trace_ids), _INDEX_BATCH):
            params: dict[str, Any] = {"ids": batch}
            predicates = [
                *scope.where(params),
                "trace_id IN {ids:Array(String)}",
                *where,
                LIVE_SQL,
            ]
            key, group = ("trace_id, ", " GROUP BY trace_id") if grouped else ("", "")
            rows += self.query(
                f"SELECT {key}{columns} FROM spans "  # noqa: S608 - fixed SQL
                f"WHERE {' AND '.join(predicates)}{group}",
                params,
            )
        return rows

    def totals_by_trace_ids(
        self, trace_ids: list[str], project_ids: list[str] | None = None
    ) -> dict[str, tuple[int | None, int | None, int | None]]:
        """``{trace_id: (root latency, prompt tokens, completion tokens)}``; a
        zero is None."""
        scope = SpanReadScope.of(project_ids=project_ids)
        latency: dict[str, int] = {}
        for row in self.by_traces(scope, trace_ids, ["latency_ms"], where=[ROOT_SQL]):
            held = latency.get(row["trace_id"], 0)
            latency[row["trace_id"]] = max(held, row["latency_ms"])
        return {
            str(trace_id): (
                latency.get(str(trace_id)) or None,
                int(prompt or 0) or None,
                int(completion or 0) or None,
            )
            for trace_id, prompt, completion in self._trace_totals(
                "sum(input_tokens), sum(output_tokens)",
                trace_ids,
                project_ids=project_ids,
            )
        }

    def cost_by_trace_ids(
        self, trace_ids: list[str], project_ids: list[str] | None = None
    ) -> dict[str, float | None]:
        """``{trace_id: summed cost}``, None when part of it is unknown."""
        return {
            str(trace_id): _complete_cost(unknown, cost)
            for trace_id, unknown, cost in self._trace_totals(
                _COST_COLUMNS, trace_ids, project_ids=project_ids
            )
        }

    _SUMS = (
        f"count(), sum(input_tokens), sum(output_tokens), {TOTAL_TOKENS_SUM}, "
        f"{_COST_COLUMNS}, min(start_ns), max(end_ns), sum(duration_ms)"
    )

    @staticmethod
    def _sums(row: Sequence[Any] | None) -> dict[str, Any]:
        """A row of ``_SUMS``."""
        spans, prompt, completion, total, unknown, cost, start, end, latency = (
            row or (0,) * 9
        )
        return {
            "span_count": int(spans or 0),
            "prompt_tokens": int(prompt or 0),
            "completion_tokens": int(completion or 0),
            "total_tokens": int(total or 0),
            "cost": _complete_cost(unknown, cost),
            "start_time": from_ns(start),
            "end_time": from_ns(end),
            "latency_ms": int(latency or 0),
        }

    def per_trace_aggregate(self, trace_ids: list[str]) -> dict[str, dict[str, Any]]:
        """``{trace_id: span count, tokens, cost, start, end, latency}``."""
        return {
            str(trace_id): self._sums(row)
            for trace_id, *row in self._trace_totals(self._SUMS, trace_ids)
        }

    def aggregate_by_trace_ids(self, trace_ids: list[str]) -> dict[str, Any]:
        """The span count, tokens and cost of all these traces together."""
        parts = [
            self._sums(row)
            for row in self._trace_totals(self._SUMS, trace_ids, grouped=False)
        ]
        total: dict[str, Any] = {
            key: sum(part[key] for part in parts)
            for key in (
                "span_count",
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
            )
        }
        costs = [part["cost"] for part in parts]
        total["cost"] = None if None in costs else math.fsum(costs)
        return total

    def trace_aggregate(self, trace_id: str) -> dict[str, Any]:
        """``aggregate_by_trace_ids`` of one trace, and when it ended."""
        sums = self.per_trace_aggregate([trace_id]).get(str(trace_id), self._sums(None))
        return {
            **{
                key: sums[key]
                for key in (
                    "span_count",
                    "prompt_tokens",
                    "completion_tokens",
                    "total_tokens",
                    "cost",
                )
            },
            "last_end": sums["end_time"],
        }

    def trace_aggregate_with_stddev(
        self, trace_ids: list[str], *, parent_only: bool = True
    ) -> dict[str, dict[str, Any]]:
        """Latency mean and population deviation, cost and tokens of each trace,
        by default of its roots only."""
        latency: dict[str, list[dict[str, Any]]] = {}
        for row in self.by_traces(
            SpanReadScope.of(),
            trace_ids,
            ["latency_ms", "total_tokens", "cost"],
            where=[ROOT_SQL] if parent_only else [],
        ):
            latency.setdefault(row["trace_id"], []).append(row)
        out = {}
        for trace_id, rows in latency.items():
            values = [row["latency_ms"] for row in rows]
            mean = math.fsum(values) / len(values)
            spread = math.fsum((value - mean) ** 2 for value in values) / len(values)
            out[trace_id] = {
                "span_count": len(rows),
                "avg_latency_ms": mean,
                "stddev_latency_ms": math.sqrt(spread),
                "cost": math.fsum(row["cost"] or 0.0 for row in rows),
                "tokens": sum(row["total_tokens"] for row in rows),
            }
        return out

    def models_by_trace_ids(
        self, trace_ids: list[str], *, project_id: str
    ) -> dict[str, str]:
        """The model of each trace: of several, the one with the most tokens,
        then the most calls. A trace that names none is absent."""
        scope = SpanReadScope.of(project_id=project_id)
        best: dict[str, tuple[int, int, str]] = {}
        for batch in batches(_unique(trace_ids), _INDEX_BATCH):
            params: dict[str, Any] = {"ids": batch}
            rows = self.query(
                f"SELECT trace_id, model, {TOTAL_TOKENS_SUM}, count() FROM spans "
                f"WHERE {' AND '.join(scope.where(params))} "  # noqa: S608
                f"AND trace_id IN {{ids:Array(String)}} AND {LIVE_SQL} "
                "GROUP BY trace_id, model",
                params,
            )
            # Sorted by name, so the first name wins a tie.
            for trace_id, model, tokens, calls in sorted(
                rows, key=lambda row: str(row[1]), reverse=True
            ):
                rank = (int(tokens or 0), int(calls or 0), str(model))
                held = best.get(str(trace_id))
                if model and (held is None or rank[:2] >= held[:2]):
                    best[str(trace_id)] = rank
        return {trace_id: rank[2] for trace_id, rank in best.items()}

    def distinct_end_users_by_trace_ids(
        self, trace_ids: list[str], project_ids: list[str] | None = None
    ) -> dict[str, set[str]]:
        """``{trace_id: its users}``, a merged user as its survivor."""
        scope = SpanReadScope.of(project_ids=project_ids)
        out: dict[str, set[str]] = {trace_id: set() for trace_id in trace_ids}
        ids = _unique(trace_ids)
        rows = [
            row
            for row in (
                self.index(scope, "trace_id", ids, fields=["end_user_id"])
                if ids and not scope.empty
                else ()
            )
            if row["end_user_id"]
        ]
        self._resolved(rows, "end_user_id", USER_REMAP)
        for row in rows:
            out.setdefault(row["trace_id"], set()).add(row["end_user_id"])
        return out

    # -- usage as the lists count it ------------------------------------------------------------

    def usage_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str,
        since: datetime | None = None,
        deadline: ReadDeadline | None = None,
    ) -> dict[str, SpanUsage]:
        """``{trace_id: its usage}``. ``since`` leaves out the days before it."""
        return self._usage(
            "trace_id",
            _unique(trace_ids),
            project_id=project_id,
            since=since,
            deadline=deadline,
        )

    def usage_by_session_ids(
        self,
        session_ids: list[str],
        *,
        project_id: str,
        since: datetime | None = None,
        deadline: ReadDeadline | None = None,
    ) -> dict[str, SpanUsage]:
        """``{id asked for: its session's usage}``, model calls below a root
        included. An id without spans is absent."""
        askers, aliases = self.resolve_ids(
            SESSION_REMAP, [value for value in session_ids if _as_uuid(value)]
        )
        usage = self._usage(
            "trace_session_id",
            sorted(aliases),
            project_id=project_id,
            since=since,
            deadline=deadline,
            group=aliases,
        )
        return {
            caller: usage[survivor]
            for survivor, callers in askers.items()
            if survivor in usage
            for caller in callers
        }

    def _usage(
        self,
        column: str,
        ids: list[str],
        *,
        project_id: str,
        since: datetime | None,
        deadline: ReadDeadline | None,
        group: Mapping[str, str] | None = None,
    ) -> dict[str, SpanUsage]:
        scope = SpanReadScope.of(project_id=project_id)
        scope.require("a usage read")
        if not ids:
            return {}
        where, params = [], {}
        if since is not None:
            aware = since.replace(tzinfo=UTC) if since.tzinfo is None else since
            day = aware.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            where = ["start_ns >= {since:Int64}"]
            params = {"since": to_ns(day)}
        rows = self.index(
            scope,
            column,
            ids,
            fields=[
                "trace_session_id",
                "name",
                "kind",
                "status",
                "cost",
                "total_tokens",
                "prompt_tokens",
                "completion_tokens",
                "operation",
                "contribution",
                "usage_scope",
            ],
            where=where,
            params=params,
            deadline=deadline,
        )
        units: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in rows:
            key = row[column] if group is None else group[row[column]]
            units.setdefault((key, row["trace_id"]), []).append(row)
        # Only a trace with a summary span needs its tree, a slow column.
        summarized = [
            row
            for spans in units.values()
            if any(_is_usage_summary(span) for span in spans)
            for row in spans
        ]
        if summarized:
            parents = {
                (row["trace_id"], row["id"]): row["parent_span_id"]
                for row in self.load(
                    scope, summarized, ["parent_span_id"], deadline=deadline
                )
            }
            for row in summarized:
                row["parent_span_id"] = parents.get((row["trace_id"], row["id"]), "")
        totals: dict[str, list[SpanUsage]] = {}
        for (key, _), spans in units.items():
            totals.setdefault(key, []).append(trace_usage(spans))
        return {
            key: SpanUsage(
                cost=None
                if any(part.cost is None for part in parts)
                else math.fsum(part.cost or 0.0 for part in parts),
                tokens=sum(part.tokens for part in parts),
                failed_traces=sum(part.failed_traces for part in parts),
            )
            for key, parts in totals.items()
        }

    # -- what a trace did -------------------------------------------------------------------------

    def activity_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str,
        media_patterns: tuple[str, str],
        field_chars: int = 1000,
        per_trace: int = 100,
        error_chars: int = 300,
        count_media: bool = True,
    ) -> list[dict[str, Any]]:
        """The child spans a transcript shows, by trace, start and id: tool
        calls, failed steps, and steps whose input holds an image or audio part.

        ``media_patterns`` are the image and the audio regex, counted in the
        input as ``images`` and ``audio``; ``count_media=False`` is for patterns
        that match nothing. Text is cut to ``field_chars`` and ``error_chars``,
        with the full lengths beside it. A trace gives at most ``per_trace``
        spans, failed ones first, and ``in_trace`` says how many tool calls and
        failed steps it has.
        """
        scope = SpanReadScope.of(project_id=project_id)
        scope.require("activity_by_trace_ids")
        ids = _unique(trace_ids)
        if not ids:
            return []
        index = self.index(scope, "trace_id", ids, fields=("kind", "status"))
        media = [
            f"countMatches(ifNull(input, ''), {{{name}:String}})"
            for name in ("image", "audio")
        ]
        wanted = f"({TYPE_SQL} = 'tool' OR status = 'ERROR')"
        if count_media:
            # Written out: a WHERE on the alias of a counted column finds nothing.
            wanted = f"({wanted} OR {media[0]} > 0 OR {media[1]} > 0)"
        else:
            index = [
                row for row in index if row["kind"] == "TOOL" or row["status"] == "ERROR"
            ]
        # TrajectDB refuses flags such as (?s), and "." stops at a line's end.
        image, audio = media_patterns
        params = {
            "chars": int(field_chars),
            "error_chars": int(error_chars),
            "image": image,
            "audio": audio,
        }
        counts = ", ".join(media) if count_media else "0 AS images, 0 AS audio"
        select = (
            f"project_id, trace_id, span_id, name, {TYPE_SQL}, start_ns, status, "
            "substringUTF8(ifNull(status_message, ''), 1, {error_chars:UInt32}), "
            "substringUTF8(ifNull(input, ''), 1, {chars:UInt32}), "
            "substringUTF8(ifNull(output, ''), 1, {chars:UInt32}), "
            "lengthUTF8(ifNull(input, '')), lengthUTF8(ifNull(output, '')), "
            f"{counts}, {ARRIVED_SQL}"
        )
        keys = (
            "trace_id",
            "id",
            "name",
            "observation_type",
            "start_time",
            "status",
            "status_message",
            "input",
            "output",
            "input_chars",
            "output_chars",
            "images",
            "audio",
            "created_at",
        )
        by_trace: dict[str, list[dict[str, Any]]] = {}
        for _, *values in self._by_identity(
            scope,
            index,
            select,
            size=_LIGHT_BATCH,
            where=[CHILD_SQL, wanted],
            params=params,
        ):
            step = dict(zip(keys, values, strict=True))
            step["start_time"] = from_ns(step["start_time"])
            step["created_at"] = from_ns(step["created_at"])
            by_trace.setdefault(step["trace_id"], []).append(step)
        out = []
        for steps in by_trace.values():
            in_trace = sum(
                step["observation_type"] == "tool" or step["status"] == "ERROR"
                for step in steps
            )
            steps.sort(key=lambda step: (step["status"] != "ERROR", *_by_start(step)))
            out += [{**step, "in_trace": in_trace} for step in steps[: int(per_trace)]]
        out.sort(key=_in_trace_order)
        return out

    def child_tree_spans_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id: str | None = None,
        project_ids: Iterable[str] | None = None,
        owner_org_id: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """``{trace_id: its spans as dicts, newest first}`` for a dataset export.
        Edited tags come back as names.

        ``owner_org_id`` is the verified owner of the projects: a span that names
        another organization raises ``ConflictingSpanOwnerError``.
        """
        scope = SpanReadScope.of(project_id=project_id, project_ids=project_ids)
        scope.require("child_tree_spans_by_trace_ids")
        rows = self.by_traces(
            scope, trace_ids, [*_CHILD_TREE_FIELDS, "org_id", "project_id"]
        )
        if owner_org_id:
            owner = str(owner_org_id)
            if any(row["org_id"] not in (None, owner) for row in rows):
                raise ConflictingSpanOwnerError(
                    "a span of the read is tagged with another organization"
                )
        result: dict[str, list[dict[str, Any]]] = {}
        for row in self.with_saved_tags(rows, names_only=True):
            result.setdefault(row["trace_id"], []).append(
                _project(row, _CHILD_TREE_FIELDS)
            )
        for spans in result.values():
            spans.sort(key=lambda span: span["start_time"] or _EPOCH, reverse=True)
        return result

    # -- sessions and users in numbers --------------------------------------------------------------

    def session_aggregate(self, session_id: str) -> dict[str, Any]:
        """Span count, tokens, cost, start and end of a session."""
        _, aliases = self.resolve_ids(SESSION_REMAP, [session_id])
        rows = self.query(
            f"SELECT {self._SUMS} FROM spans "  # noqa: S608 - fixed SQL
            f"WHERE trace_session_id IN {{ids:Array(String)}} AND {LIVE_SQL}",
            {"ids": sorted(aliases)},
        )
        sums = self._sums(rows[0] if rows else None)
        sums.pop("latency_ms")
        return sums

    def aggregate_by_session_ids(
        self, session_ids: list[str], *, project_id: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """``{id asked for: its session's numbers}``. A session without spans is
        absent."""
        askers, aliases = self.resolve_ids(SESSION_REMAP, session_ids)
        scope = SpanReadScope.of(project_id=project_id)
        index = (
            self.index(
                scope,
                "trace_session_id",
                sorted(aliases),
                fields=["trace_session_id", "total_tokens", "cost", "end_time"],
            )
            if aliases
            else []
        )
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in index:
            grouped.setdefault(aliases[row["trace_session_id"]], []).append(row)
        numbers = {
            survivor: {
                "span_count": len(rows),
                "traces_count": len({row["trace_id"] for row in rows}),
                "tokens": sum(row["total_tokens"] for row in rows),
                "cost": math.fsum(row["cost"] or 0.0 for row in rows),
                "start_time": min(row["start_time"] for row in rows),
                "end_time": max(
                    (row["end_time"] for row in rows if row["end_time"]), default=None
                ),
            }
            for survivor, rows in grouped.items()
        }
        return {
            caller: numbers[survivor]
            for survivor, callers in askers.items()
            if survivor in numbers
            for caller in callers
        }

    def aggregate_by_end_user(
        self,
        end_user_id: str,
        *,
        project_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, Any]:
        """A user's spans in numbers, from ``since`` up to but not ``until``."""
        _, aliases = self.resolve_ids(USER_REMAP, [end_user_id])
        where, params = [], {}
        for name, operator, bound in (("since", ">=", since), ("until", "<", until)):
            if bound is not None:
                where.append(f"start_ns {operator} {{{name}:Int64}}")
                params[name] = to_ns(bound)
        rows = self.index(
            SpanReadScope.of(project_id=project_id),
            "end_user_id",
            sorted(aliases),
            fields=[
                "trace_session_id",
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "cost",
                "end_time",
            ],
            where=where,
            params=params,
        )
        self._resolved(rows, "trace_session_id", SESSION_REMAP)
        sessions = {row["trace_session_id"] for row in rows} - {None}
        ends = [row["end_time"] for row in rows if row["end_time"]]
        return {
            "span_count": len(rows),
            "trace_count": len({row["trace_id"] for row in rows}),
            "session_count": len(sessions),
            "prompt_tokens": sum(row["prompt_tokens"] for row in rows),
            "completion_tokens": sum(row["completion_tokens"] for row in rows),
            "total_tokens": sum(row["total_tokens"] for row in rows),
            "cost": math.fsum(row["cost"] or 0.0 for row in rows),
            "first_seen": min((row["start_time"] for row in rows), default=None),
            "last_seen": max(ends, default=None),
        }

    # -- filtered counts and series ---------------------------------------------------------------------

    def _filters(
        self,
        *,
        project_id: str | None = None,
        trace_ids: list[str] | None = None,
        observation_type: Collection[str] | str | None = None,
        session_id: Collection[str] | str | None = None,
        status_filter: str | None = None,
        created_at_gte: datetime | None = None,
        created_at_range: tuple[datetime, datetime] | None = None,
        created_at_half_open_range: tuple[datetime, datetime] | None = None,
        start_time_gte: datetime | None = None,
        start_time_range: tuple[datetime, datetime] | None = None,
    ) -> tuple[list[str], dict[str, Any]] | None:
        """``(predicates, parameters)`` of an eval task's filters, None when a
        filter with an empty list matches nothing."""
        params: dict[str, Any] = {}
        where = SpanReadScope.of(project_id=project_id).where(params)
        if trace_ids is not None:
            if not (ids := _unique(trace_ids)):
                return None
            where.append("trace_id IN {trace_ids:Array(String)}")
            params["trace_ids"] = ids
        if observation_type is not None and observation_type != "":
            if not _listed(observation_type):
                return None
            where += _type_filter(observation_type, params)
        if session_id:
            if not (sessions := _listed(session_id)):
                return None
            _, aliases = self.resolve_ids(SESSION_REMAP, sessions)
            where.append("trace_session_id IN {session_ids:Array(String)}")
            params["session_ids"] = sorted(aliases)
        if status_filter:
            # The server stores a status in upper case.
            where.append("status = {status:String}")
            params["status"] = status_filter.upper()
        bounds = [
            (ARRIVED_SQL, ">=", created_at_gte),
            ("start_ns", ">=", start_time_gte),
        ]
        if created_at_range:
            bounds.append((ARRIVED_SQL, ">=", created_at_range[0]))
            bounds.append((ARRIVED_SQL, "<=", created_at_range[1]))
        if created_at_half_open_range:
            bounds.append((ARRIVED_SQL, ">=", created_at_half_open_range[0]))
            bounds.append((ARRIVED_SQL, "<", created_at_half_open_range[1]))
        if start_time_range:
            bounds.append(("start_ns", ">=", start_time_range[0]))
            bounds.append(("start_ns", "<", start_time_range[1]))
        for number, (column, operator, bound) in enumerate(bounds):
            if bound is not None:
                where.append(f"{column} {operator} {{bound_{number}:Int64}}")
                params[f"bound_{number}"] = to_ns(_as_datetime(bound))
        return where, params

    def count_with_filters(
        self,
        *,
        project_id: str | None = None,
        trace_ids: list[str] | None = None,
        observation_type: list[str] | str | None = None,
        session_id: str | list[str] | None = None,
        created_at_gte: datetime | None = None,
        created_at_range: tuple[datetime, datetime] | None = None,
        created_at_half_open_range: tuple[datetime, datetime] | None = None,
        start_time_gte: datetime | None = None,
        start_time_range: tuple[datetime, datetime] | None = None,
        roots_only: bool = False,
    ) -> int:
        """How many spans match, or with ``roots_only`` how many traces have a
        root that does. ``created_at_*`` is when a span arrived and
        ``start_time_*`` when it ran."""
        filters = self._filters(
            project_id=project_id,
            trace_ids=trace_ids,
            observation_type=observation_type,
            session_id=session_id,
            created_at_gte=created_at_gte,
            created_at_range=created_at_range,
            created_at_half_open_range=created_at_half_open_range,
            start_time_gte=start_time_gte,
            start_time_range=start_time_range,
        )
        if filters is None:
            return 0
        where, params = filters
        if roots_only:
            return self._count([*where, ROOT_SQL], params, "uniqExact(trace_id)")
        return self._count(where, params)

    def recent_ids_with_filters(
        self,
        *,
        project_id: str,
        limit: int,
        observation_type: list[str] | str | None = None,
        created_at_gte: datetime | None = None,
        created_at_range: tuple[datetime, datetime] | None = None,
    ) -> list[str]:
        """The ids of the project's newest matching spans, at most ``limit``."""
        filters = self._filters(
            project_id=project_id,
            observation_type=observation_type,
            created_at_gte=created_at_gte,
            created_at_range=created_at_range,
        )
        if not project_id or limit <= 0 or filters is None:
            return []
        rows = self.rows(
            _IDENTITY,
            *filters,
            tail=f"ORDER BY start_ns DESC, span_id LIMIT {int(limit)}",
        )
        rows.sort(key=lambda row: row["id"])
        rows.sort(key=lambda row: row["start_time"], reverse=True)
        return list(dict.fromkeys(row["id"] for row in rows))

    def distinct_session_ids_with_filters(
        self,
        *,
        project_id: str | None = None,
        trace_ids: list[str] | None = None,
        observation_type: list[str] | str | None = None,
        session_id: str | list[str] | None = None,
        created_at_gte: datetime | None = None,
        created_at_range: tuple[datetime, datetime] | None = None,
    ) -> list[str]:
        """The sessions with a matching span, a merged one as its survivor.
        Pass ``project_id``: the table holds every tenant's spans."""
        filters = self._filters(
            project_id=project_id,
            trace_ids=trace_ids,
            observation_type=observation_type,
            session_id=session_id,
            created_at_gte=created_at_gte,
            created_at_range=created_at_range,
        )
        if filters is None:
            return []
        where, params = filters
        rows = self.query(
            "SELECT trace_session_id, count() FROM spans "
            f"WHERE {' AND '.join([*where, LIVE_SQL])} "  # noqa: S608 - fixed SQL
            "GROUP BY trace_session_id",
            params,
        )
        ids = [found for row in rows if (found := optional_id(row[0]))]
        groups = self.remap_groups(SESSION_REMAP, ids)
        return list(dict.fromkeys(groups.get(value, value) for value in ids))

    _WINDOW = (
        f"count(), countIf(status = 'ERROR'), {TOTAL_TOKENS_SUM}, sum(cost_usd), "
        "avg(duration_ms)"
    )

    @staticmethod
    def _window(row: Sequence[Any] | None) -> dict[str, Any]:
        spans, errors, tokens, cost, latency = row or (0,) * 5
        return {
            "span_count": int(spans or 0),
            "error_count": int(errors or 0),
            "tokens": int(tokens or 0),
            "cost": float(cost or 0.0),
            "latency_ms": float(latency or 0.0),
        }

    def time_bucket_aggregate_with_filters(
        self,
        *,
        interval: str,
        since: datetime,
        until: datetime,
        project_id: str | None = None,
        trace_ids: list[str] | None = None,
        observation_type: list[str] | str | None = None,
        session_id: str | None = None,
        status_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        """Spans, errors, tokens, cost and mean latency for each hour, day, week
        (from Monday) or month that has a span."""
        bucket = _BUCKETS.get(interval)
        if bucket is None:
            raise ValueError(
                f"interval={interval!r} not in {{'hour','day','week','month'}}"
            )
        filters = self._filters(
            project_id=project_id,
            trace_ids=trace_ids,
            observation_type=observation_type,
            session_id=session_id,
            status_filter=status_filter,
            start_time_range=(since, until),
        )
        if filters is None:
            return []
        where, params = filters
        rows = self.query(
            f"SELECT {bucket} AS bucket, {self._WINDOW} FROM spans "  # noqa: S608
            f"WHERE {' AND '.join([*where, LIVE_SQL])} GROUP BY bucket",
            params,
        )
        series = [
            {"bucket": from_ns(start), **self._window(row)} for start, *row in rows
        ]
        return sorted(series, key=lambda point: point["bucket"] or _EPOCH)

    def time_bucket_aggregate(
        self,
        project_id: str,
        *,
        interval: str = "hour",
        since: datetime,
        until: datetime,
        observation_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """``time_bucket_aggregate_with_filters`` without the errors."""
        series = self.time_bucket_aggregate_with_filters(
            interval=interval,
            since=since,
            until=until,
            project_id=project_id,
            observation_type=observation_type or None,
        )
        for point in series:
            del point["error_count"]
        return series

    def aggregate_window_with_filters(
        self,
        *,
        since: datetime,
        until: datetime,
        project_id: str | None = None,
        trace_ids: list[str] | None = None,
        observation_type: list[str] | str | None = None,
        session_id: str | None = None,
        status_filter: str | None = None,
    ) -> dict[str, Any]:
        """One window of ``time_bucket_aggregate_with_filters``."""
        filters = self._filters(
            project_id=project_id,
            trace_ids=trace_ids,
            observation_type=observation_type,
            session_id=session_id,
            status_filter=status_filter,
            start_time_range=(since, until),
        )
        if filters is None:
            return self._window(None)
        where, params = filters
        rows = self.query(
            f"SELECT {self._WINDOW} FROM spans "  # noqa: S608 - fixed SQL
            f"WHERE {' AND '.join([*where, LIVE_SQL])}",
            params,
        )
        return self._window(rows[0] if rows else None)

    def per_project_group_by_name(
        self,
        project_id: str,
        *,
        observation_type: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        status_filter: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """The most used span names of a project, with their errors, mean latency
        and cost."""
        params: dict[str, Any] = {}
        where = self._project_filter(project_id, params, observation_type, None)
        for name, operator, bound in (("since", ">=", since), ("until", "<", until)):
            if bound is not None:
                where.append(f"start_ns {operator} {{{name}:Int64}}")
                params[name] = to_ns(bound)
        if status_filter:
            where.append("status = {status:String}")
            params["status"] = status_filter.upper()
        rows = self.query(
            "SELECT name, count() AS used, countIf(status = 'ERROR'), "
            "avg(duration_ms), sum(cost_usd) FROM spans "
            f"WHERE {' AND '.join([*where, LIVE_SQL])} "  # noqa: S608 - fixed SQL
            f"GROUP BY name ORDER BY used DESC, name LIMIT {int(limit)}",
            params,
        )
        return [
            {
                "name": text(name),
                "usage_count": int(used or 0),
                "error_count": int(errors or 0),
                "avg_latency": float(latency or 0.0),
                "total_cost": float(cost or 0.0),
            }
            for name, used, errors, latency, cost in rows
        ]

    def per_project_version_metric_aggregate(
        self, project_version_ids: list[str], *, observation_type: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """``{project version: spans, traces, latency of roots and of all spans,
        cost and tokens}``."""
        ids = _unique(project_version_ids)
        if not ids:
            return {}
        params: dict[str, Any] = {"ids": ids}
        version = "attributes['project_version_id']"
        where = [f"{version} IN {{ids:Array(String)}}"]
        if observation_type:
            where += _type_filter(observation_type, params)
        rows = self.query(
            f"SELECT {version}, count(), uniqExact(trace_id), "
            f"avgIf(duration_ms, {ROOT_SQL}), avg(duration_ms), avg(cost_usd), "
            f"{TOTAL_TOKENS_SUM}, sum(cost_usd) FROM spans "
            f"WHERE {' AND '.join([*where, LIVE_SQL])} "  # noqa: S608 - fixed SQL
            f"GROUP BY {version}",
            params,
        )

        def number(value: Any) -> float | None:
            return None if value is None else float(value)

        return {
            str(version): {
                "span_count": int(spans or 0),
                "trace_count": int(traces or 0),
                "avg_latency_root": number(root_latency),
                "avg_latency": number(latency),
                "avg_cost": number(cost),
                "total_tokens": int(tokens or 0),
                "total_cost": float(total or 0.0),
            }
            for version, spans, traces, root_latency, latency, cost, tokens, total in rows
        }

    # -- neighbours ------------------------------------------------------------------------------------

    def prev_next_span_by_start_time(
        self,
        *,
        project_id: str,
        span_id: str,
        project_version_id: str | None = None,
        observation_type: str | None = None,
    ) -> tuple[str | None, str | None]:
        """The ids of the spans before and after this one in the project, by
        start and id, among those of the same version and type."""
        params: dict[str, Any] = {}
        where = self._project_filter(
            project_id, params, observation_type, project_version_id
        )
        return self._neighbours(where, params, "span_id", str(span_id))

    def prev_next_trace_by_start_time(
        self, *, project_id: str, trace_id: str, project_version_id: str | None = None
    ) -> tuple[str | None, str | None]:
        """``prev_next_span_by_start_time`` for traces, by the start of their
        root."""
        params: dict[str, Any] = {}
        where = self._project_filter(project_id, params, None, project_version_id)
        return self._neighbours([*where, ROOT_SQL], params, "trace_id", str(trace_id))

    def _neighbours(
        self, where: list[str], params: dict[str, Any], column: str, anchor: str
    ) -> tuple[str | None, str | None]:
        key = "id" if column == "span_id" else "trace_id"
        found = self.rows(
            _IDENTITY,
            [*where, f"{column} = {{anchor:String}}"],
            {**params, "anchor": anchor},
            tail="ORDER BY start_ns LIMIT 1",
        )
        if not found:
            return None, None
        at = to_ns(found[0]["start_time"])
        # Two spans may start together: those are ordered by id here, and the
        # server only looks before and after that instant.
        ties = sorted(
            {
                row[key]
                for row in self.rows(
                    _IDENTITY, [*where, "start_ns = {at:Int64}"], {**params, "at": at}
                )
            }
            | {anchor}
        )
        place = ties.index(anchor)

        def beyond(operator: str, direction: str) -> str | None:
            rows = self.rows(
                _IDENTITY,
                [*where, f"start_ns {operator} {{at:Int64}}"],
                {**params, "at": at},
                tail=f"ORDER BY start_ns {direction}, {column} {direction} LIMIT 1",
            )
            return rows[0][key] if rows else None

        before = ties[place - 1] if place else beyond("<", "DESC")
        after = ties[place + 1] if place + 1 < len(ties) else beyond(">", "ASC")
        return before, after

    # -- spans as other shapes -----------------------------------------------------------------------------

    @staticmethod
    def parsing_evaltask_filters_for_ch(filters: dict) -> dict[str, Any]:
        """An eval task's stored filters as arguments of ``count_with_filters``.
        ``span_attributes_filters`` are not among them."""
        out: dict[str, Any] = {}
        if not filters:
            return out
        if observation_type := filters.get("observation_type"):
            out["observation_type"] = observation_type
        if session_id := filters.get("session_id"):
            out["session_id"] = (
                [str(value) for value in session_id]
                if isinstance(session_id, (list, tuple, set))
                else str(session_id)
            )
        window = filters.get("date_range")
        if isinstance(window, (list, tuple)) and len(window) == 2:
            out["created_at_range"] = (window[0], window[1])
        if created_at := filters.get("created_at"):
            out["created_at_gte"] = created_at
        if project_id := filters.get("project_id"):
            out["project_id"] = str(project_id)
        return out

    @staticmethod
    def input_as_json(span: TrajectDbSpan) -> Any:
        return _maybe_json(span.input)

    @staticmethod
    def output_as_json(span: TrajectDbSpan) -> Any:
        return _maybe_json(span.output)

    @staticmethod
    def attributes_extra_as_dict(span: TrajectDbSpan) -> dict:
        extra = _json_or(span.attributes_extra, {})
        return extra if isinstance(extra, dict) else {}

    @staticmethod
    def to_django_dict(span: TrajectDbSpan) -> dict[str, Any]:
        """The span as ``ObservationSpanSerializer`` returns it."""
        return {
            "id": span.id,
            "project": span.project_id,
            "project_version": span.project_version_id,
            "trace": span.trace_id,
            "parent_span_id": span.parent_span_id or None,
            "name": span.name,
            "observation_type": span.observation_type,
            "start_time": span.start_time.isoformat() if span.start_time else None,
            "end_time": span.end_time.isoformat() if span.end_time else None,
            "input": _maybe_json(span.input),
            "output": _maybe_json(span.output),
            "model": span.model,
            "model_parameters": None,
            "latency_ms": span.latency_ms,
            "org_id": span.org_id,
            "org_user_id": None,
            "prompt_tokens": span.prompt_tokens,
            "completion_tokens": span.completion_tokens,
            "total_tokens": span.total_tokens,
            "response_time": None,
            "eval_id": None,
            "cost": span.cost,
            "status": span.status,
            "status_message": span.status_message,
            "tags": _json_or(span.tags, []),
            "metadata": nonspan_attributes(span.metadata),
            "span_events": stored_events(span.span_events),
            "provider": span.provider,
            "provider_logo": _PROVIDER_LOGOS.get((span.provider or "").lower()),
            "span_attributes": span_attributes(span),
            "custom_eval_config": span.custom_eval_config_id,
            "eval_status": span.eval_status,
            "prompt_version": span.prompt_version_id,
        }


# -- helpers ---------------------------------------------------------------------------------------------


def _as_datetime(value: Any) -> datetime:
    """A stored eval task filter holds its times as ISO text."""
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _json_or(value: Any, default: Any) -> Any:
    if not isinstance(value, str):
        return default if value is None else value
    try:
        return json.loads(value) if value else default
    except ValueError:
        return default


def _maybe_json(value: str) -> Any:
    """Parsed JSON, the text itself when it is none, None when empty."""
    return _json_or(value, value or None)


def _packed(
    wanted: Mapping[str, set[str]], size: int
) -> Iterator[list[tuple[str, list[str]]]]:
    """The spans of each trace in groups of at most ``size`` spans and
    ``_MAX_BRANCHES`` traces."""
    group: list[tuple[str, list[str]]] = []
    held = 0
    for trace_id, span_ids in wanted.items():
        for part in batches(sorted(span_ids), size):
            if group and (held + len(part) > size or len(group) == _MAX_BRANCHES):
                yield group
                group, held = [], 0
            group.append((trace_id, part))
            held += len(part)
    if group:
        yield group


def _first_per_trace(rows: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
    taken: dict[str, int] = {}
    kept = []
    for row in rows:
        taken[row["trace_id"]] = taken.get(row["trace_id"], 0) + 1
        if taken[row["trace_id"]] <= count:
            kept.append(row)
    return kept


def _projection(columns: list[str] | None, include_heavy: bool) -> list[str]:
    fields = list(SPAN_FIELDS if columns is None else columns)
    unknown = [name for name in fields if name not in SPAN_FIELDS]
    if not fields:
        raise ValueError("columns must name at least one span column")
    if unknown:
        raise ValueError(f"unknown span column(s): {', '.join(unknown)}")
    return fields if include_heavy else [f for f in fields if f not in _HEAVY_FIELDS]


def _project(row: Mapping[str, Any], columns: Iterable[str]) -> dict[str, Any]:
    return {name: row[name] if name in row else "" for name in columns}


def _root_input_texts(row: Mapping[str, Any]) -> Iterator[str]:
    yield row["input"]
    for key, value in row["attrs_string"].items():
        if key == "input.value" or (
            key.startswith("conversation.transcript.")
            and key.endswith(".message.content")
        ):
            yield value


def _simulation_mark_only(resource_attrs: str) -> str:
    from tracer.services.simulation_visibility import (
        RESOURCE_MARK_KEY,
        SIMULATION_ORIGIN_VALUE,
    )

    resource = _json_or(resource_attrs, {})
    if not isinstance(resource, dict) or resource.get(RESOURCE_MARK_KEY) is None:
        return ""
    return json.dumps({RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE})


def _is_usage_summary(span: Mapping[str, Any]) -> bool:
    return span["kind"] != "LLM" and (
        span["name"] == _USAGE_SUMMARY_NAME or span["operation"] == "invoke_agent"
    )


def repeated_summary_ids(spans: Sequence[Mapping[str, Any]]) -> set[str]:
    """The ids of one trace's spans that repeat the usage of model calls below
    them.

    Such a span's cost and tokens equal the sum of those calls, all four numbers.
    A Pydantic run is compared with its direct children, a GenAI agent with every
    model call beneath it.

    An id can stand for several spans. Each call with it counts, and it is an
    id of a summary only when every summary that has it repeats its calls.
    """
    children: dict[str, list[Mapping[str, Any]]] = {}
    for span in spans:
        children.setdefault(span.get("parent_span_id") or "", []).append(span)
    repeated, own = set(), set()
    for span in spans:
        if not _is_usage_summary(span) or span["contribution"] == "none":
            continue
        below = children.get(span["id"], [])
        if span["name"] != _USAGE_SUMMARY_NAME:
            below, pending, seen = [], [span["id"]], {span["id"]}
            while pending:
                # Every child is a call of its own; only the walk down is once
                # for an id, so that a loop of parents ends.
                for child in children.get(pending.pop(), ()):
                    if child["kind"] == "LLM":
                        below.append(child)
                    if child["id"] not in seen:
                        seen.add(child["id"])
                        pending.append(child["id"])
        if not below or not all(
            math.isclose(
                span[name] or 0,
                math.fsum(child[name] or 0 for child in below),
                rel_tol=1e-9 if name == "cost" else 0,
                abs_tol=1e-18 if name == "cost" else 0,
            )
            for name in ("cost", "total_tokens", "prompt_tokens", "completion_tokens")
        ):
            own.add(span["id"])
        else:
            repeated.add(span["id"])
    return repeated - own


def billable_spans(
    spans: Sequence[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], bool]:
    """The spans of one trace whose usage counts, and whether the price of one of
    them is unknown. A span is a row with the narrow fields; those of a trace
    with a summary span hold ``parent_span_id`` too."""
    repeated = repeated_summary_ids(spans)
    # A model call is no summary, whatever id it shares with one.
    counted = [
        span
        for span in spans
        if span["contribution"] != "none"
        and (span["kind"] == "LLM" or span["id"] not in repeated)
    ]
    unknown = any(
        span["cost"] is None
        and (
            span["kind"] == "LLM"
            or span["usage_scope"] == "turn"
            or span["total_tokens"] > 0
            or span["prompt_tokens"] > 0
            or span["completion_tokens"] > 0
        )
        for span in counted
    )
    return counted, unknown


def trace_usage(spans: Sequence[Mapping[str, Any]]) -> SpanUsage:
    """What one trace used."""
    counted, unknown = billable_spans(spans)
    return SpanUsage(
        cost=None if unknown else math.fsum(span["cost"] or 0.0 for span in counted),
        tokens=sum(span["total_tokens"] for span in counted),
        failed_traces=int(any(span["status"].upper() == "ERROR" for span in spans)),
    )


_CHILD_TREE_FIELDS: tuple[str, ...] = (
    "id",
    "trace_id",
    "parent_span_id",
    "name",
    "observation_type",
    "operation_name",
    "status",
    "status_message",
    "model",
    "provider",
    "input",
    "output",
    "metadata",
    "attrs_string",
    "attrs_number",
    "attrs_bool",
    "attributes_extra",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "latency_ms",
    "cost",
    "tags",
    "span_events",
    "start_time",
)

# Name of an exported field -> the span fields it is made of.
EXPORT_FIELD_COLUMNS: dict[str, set[str]] = {
    "project": {"project_id"},
    "trace": {"trace_id"},
    "session_id": {"trace_session_id"},
    "id": set(),
    "resource_attributes": {"resource_attrs"},
    "span_attributes": {
        "attrs_string",
        "attrs_number",
        "attrs_bool",
        "attributes_extra",
    },
    "model_parameters": {"attributes_extra"},
    "input_images": {"attributes_extra"},
    "eval_input": {"attributes_extra"},
    "eval_attributes": {"attributes_extra"},
    **{
        name: {name}
        for name in (
            "project_id",
            "trace_id",
            "trace_session_id",
            "parent_span_id",
            "name",
            "observation_type",
            "operation_name",
            "start_time",
            "end_time",
            "latency_ms",
            "model",
            "provider",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "cost",
            "status",
            "status_message",
            "tags",
            "metadata",
            "span_events",
            "resource_attrs",
            "input",
            "output",
            "eval_status",
            "semconv_source",
        )
    },
}
_EXPORT_COLUMNS = frozenset().union(*EXPORT_FIELD_COLUMNS.values())


def _export_columns(field_names: Iterable[str]) -> list[str]:
    wanted: set[str] = set()
    for name in field_names:
        wanted |= EXPORT_FIELD_COLUMNS.get(name, {name})
    return sorted(wanted & _EXPORT_COLUMNS)


def merge_span_attributes(
    attrs_string: dict[str, Any] | None,
    attrs_number: dict[str, Any] | None,
    attrs_bool: dict[str, Any] | None,
    attributes_extra: Any,
) -> dict[str, Any]:
    """One ``span_attributes`` dict: the typed maps, then ``attributes_extra``
    (text or dict) over them. Text that is not JSON is skipped."""
    out: dict[str, Any] = {**(attrs_string or {}), **(attrs_number or {})}
    out.update({key: bool(value) for key, value in (attrs_bool or {}).items()})
    extra = _json_or(attributes_extra, {})
    if isinstance(extra, dict):
        out.update(extra)
    merged: dict[str, Any] = stored_file_attributes(out, ch_numbers=True)
    return merged


def span_attributes(span: TrajectDbSpan) -> dict[str, Any]:
    return merge_span_attributes(
        span.attrs_string, span.attrs_number, span.attrs_bool, span.attributes_extra
    )


def span_to_annotation_source_dict(span: TrajectDbSpan) -> dict[str, Any]:
    """The span as the annotation queue shows it, for its preview and its
    content alike."""
    return {
        "type": "observation_span",
        "span_id": str(span.id),
        "trace_id": str(span.trace_id) if span.trace_id else None,
        "name": span.name or "",
        "observation_type": span.observation_type or "",
        "project_id": str(span.project_id) if span.project_id else None,
        "created_at": span.start_time,
        "updated_at": span.end_time,
        "start_time": span.start_time,
        "end_time": span.end_time,
        "input": _maybe_json(span.input),
        "output": _maybe_json(span.output),
        "metadata": nonspan_attributes(span.metadata),
        "events": stored_events(span.span_events),
        "latency_ms": span.latency_ms,
        "response_time_ms": span.latency_ms,
        "model": span.model or None,
        "provider": span.provider or None,
        "cost": span.cost,
        "prompt_tokens": span.prompt_tokens,
        "completion_tokens": span.completion_tokens,
        "total_tokens": span.total_tokens,
        "status": span.status or None,
        "status_message": span.status_message or None,
        "tags": _json_or(span.tags, []),
        "span_attributes": span_attributes(span),
        "resource_attributes": nonspan_attributes(span.resource_attrs),
        "eval_attributes": {},
    }


_PROVIDER_LOGOS: dict[str, str] = {
    "openai": "https://app.futureagi.com/static/providers/openai.svg",
    "anthropic": "https://app.futureagi.com/static/providers/anthropic.svg",
    "google": "https://app.futureagi.com/static/providers/google.svg",
    "gcp.vertex.agent": "https://app.futureagi.com/static/providers/google.svg",
    "vapi": "https://app.futureagi.com/static/providers/vapi.svg",
    "retell": "https://app.futureagi.com/static/providers/retell.svg",
}


# -- opening a reader ----------------------------------------------------------------------------------------


def get_reader(deadline: ReadDeadline | None = None) -> TrajectDbSpanReader:
    """A reader on the configured TrajectDB, for use in a ``with`` block."""
    return TrajectDbSpanReader(deadline=deadline)


@contextmanager
def reader_with_server_cap(
    execution_cap_ms: int,
    reader_factory: Callable[[], TrajectDbSpanReader] | None = None,
) -> Iterator[TrajectDbSpanReader]:
    """A reader that stops, and cancels, a statement after
    ``execution_cap_ms``."""
    with (reader_factory or get_reader)() as reader:
        reader.timeout_ms = int(execution_cap_ms)
        yield reader


__all__ = [
    "EXPORT_FIELD_COLUMNS",
    "LEAN_FIELDS",
    "SPAN_FIELDS",
    "BoundedSpanList",
    "ConflictingSpanOwnerError",
    "SessionRootId",
    "SpanReadScope",
    "SpanScalarMetrics",
    "SpanScope",
    "SpanUsage",
    "TraceUnit",
    "TrajectDbSpan",
    "TrajectDbSpanReader",
    "UnscopedSpanReadError",
    "billable_spans",
    "decode_rows",
    "get_reader",
    "merge_span_attributes",
    "reader_with_server_cap",
    "select_sql",
    "span_attributes",
    "span_to_annotation_source_dict",
    "typed_attributes",
]
