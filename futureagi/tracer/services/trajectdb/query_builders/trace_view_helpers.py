"""What the trace, span and voice-call views read from TrajectDB.

A list page is one keyset statement over the whole request window, then a read
of the page's own spans by id. TrajectDB finds the newest N roots of a month as
fast as those of an hour, so the window is not walked in slices.

What was measured on 1.14.2 with 60,000 spans, and is kept to here:

* A read of ``attributes['key']`` or of a narrow column takes 0.02 s. One that
  touches ``parent_span_id``, an added column, ``lowerUTF8`` or ``toTypeName``
  takes 0.4 s with an ``ORDER BY`` and a ``LIMIT``, and 2 s without. So the
  roots are read by the mark the writers leave (``filters.root_arms``).
* ``attrs_number['key']`` also returns text. The type a sender used is
  ``toTypeName(attributes['key'])``; it is tested in an outer select, on the
  rows the cheap comparison left.
* No name and no value is written into a statement: both are bound. Doubling a
  quote is not enough, since the server also reads ``\\'`` as one.
* A failed read raises. It never looks like an empty page.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple, NotRequired, TypedDict, cast
from uuid import UUID

import structlog

from tracer.models.observability_provider import VOICE_CALL_PROVIDERS
from tracer.services.read_deadlines.read_deadline import (
    ReadDeadline,
    ReadDeadlineExceeded,
)
from tracer.services.read_deadlines.runtime_cohorts import (
    latency_cohort_token,
    resolve_cohort,
)
from tracer.services.trajectdb.errors import TrajectDbRateLimitError
from tracer.services.trajectdb.params import text_literal
from tracer.services.trajectdb.query_builders.base import (
    NIL_UUID,
    BaseQueryBuilder,
    _column_id,
    _filter_config,
)
from tracer.services.trajectdb.query_builders.evals import (
    ANNOTATION_TABLE,
    EVAL_LIVE_PREDICATE,
    EVAL_TABLE,
    _eval_time_sql,
)
from tracer.services.trajectdb.query_builders.filters import (
    FilterTranslationError as UnsupportedFilterShapeError,
)
from tracer.services.trajectdb.query_builders.filters import (
    ROOT_MARK_SQL,
    indexed_arms,
    is_large_number,
    large_number_sql,
    normalize_filter_op,
    root_arms,
    union_sql,
)
from tracer.services.trajectdb.query_builders.skill_runtime import SkillLoadSource
from tracer.services.trajectdb.query_builders.trace_skills import (
    SkillTraceFilter,
    is_skill_filter,
    validate_skill_filter_groups,
)
from tracer.services.trajectdb.query_builders.trace_usage import trace_totals_sql
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.skill_bounds import SkillEvidenceWindow
from tracer.services.trajectdb.span_reader import (
    _COLUMNS_AMONG_ATTRIBUTES,
    SpanReadScope,
    TrajectDbSpanReader,
    batches,
    billable_spans,
    from_ns,
    merge_span_attributes,
    to_ns,
)
from tracer.services.trajectdb.trace_detail_reads import (
    MAX_ACCESSIBLE_PROJECTS,
    MAX_TRACE_DETAIL_ANNOTATION_LABELS,
    MAX_TRACE_DETAIL_EVAL_CONFIGS,
    TRACE_DETAIL_DEADLINE_MS,
    TraceDetailNotFound,
    UnstampedScores,
    _loop_breaks,
    read_saved_tags,
    read_trace_detail,
    without_quoted_recordings,
)
from tracer.services.trajectdb.writers.tags import (
    ENTITY_SPAN,
    ENTITY_TRACE,
    build_saved_tags_query,
    parse_ingested_tags,
    saved_tags_from_rows,
    tags_to_text,
)
from tracer.utils.filter_operators import normalize_col_type

logger = structlog.get_logger(__name__)

# A trace's spans hardly ever start before its root. The lists look this far
# back from the window for a span that satisfies an any-span filter.
CHILD_START_FLOOR = timedelta(days=7)
# More rows than this for one page is a refusal, never a cut result.
MAX_PAGE_EVAL_ROWS = 50_000
MAX_PAGE_ATTRIBUTE_ROWS = 50_000
MAX_SCORED_SPANS = 50_000
_MICROSECOND = 1_000
_ID_BATCH = 2_000

Row = dict[str, Any]


# -- running statements ----------------------------------------------------------


@dataclass
class ViewQueryResult:
    """Rows by column, with the time the read took."""

    data: list[Row] = field(default_factory=list)
    row_count: int = 0
    query_time_ms: float = 0.0
    query_count: int = 1


class ResultLimitExceeded(TrajectDbRateLimitError):
    """A page needs more rows than its limit. The view answers 503."""


class SpanTraceMapIntegrityError(ReadDeadlineExceeded):
    """A scored span belongs to more than one live trace."""


class TraceViewQueryService(TrajectDbQueryService):
    """The reads of the trace and span views that need no list builder."""

    def run(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
        max_rows: int | None = None,
    ) -> ViewQueryResult:
        """Run one SELECT. With ``max_rows`` the statement must hold a ``LIMIT``
        one above it; a full answer raises ``ResultLimitExceeded``."""
        result = self.execute(sql, params, timeout_ms=timeout_ms)
        if max_rows is not None and result.row_count > max_rows:
            raise ResultLimitExceeded("the page needs too many rows")
        return ViewQueryResult(
            result.as_dicts(), result.row_count, float(result.elapsed_ms)
        )

    def reader(self, timeout_ms: int | None = None) -> TrajectDbSpanReader:
        return TrajectDbSpanReader(self.client, timeout_ms=timeout_ms)

    def get_span_trace_map(
        self,
        trace_ids: Iterable[Any],
        *,
        project_id: str | None = None,
        trace_identities: Iterable[tuple[str, str]] | None = None,
        scored_span_ids: Iterable[str] | None = None,
        scored_span_identities: Iterable[tuple[str, str]] | None = None,
        timeout_ms: int | None = None,
    ) -> dict[Any, Any]:
        """The trace of each scored span that is in one of the traces asked for.

        ``{span id: trace id}`` within ``project_id``, or, for an organization
        page, ``{(project, span id): (project, trace id)}``. A span id that is
        live in two of the traces raises: nothing says whose its score is.
        """
        if trace_identities is None:
            if not project_id:
                raise ValueError("a span lookup needs its project")
            wanted = {(str(project_id), str(trace)) for trace in trace_ids if trace}
            scored = {(str(project_id), str(span)) for span in scored_span_ids or ()}
        else:
            wanted = {(str(p), str(t)) for p, t in trace_identities if p and t}
            scored = {(str(p), str(s)) for p, s in scored_span_identities or ()}
        if not wanted or not scored:
            return {}
        if len(scored) > MAX_SCORED_SPANS:
            raise ResultLimitExceeded("too many scored spans")
        reader = self.reader(timeout_ms)
        found: dict[tuple[str, str], str] = {}
        for project in sorted({p for p, _ in wanted}):
            ids = sorted(trace for p, trace in wanted if p == project)
            scope = SpanReadScope.of(project_id=project)
            for row in reader.index(scope, "trace_id", ids):
                key = (project, row["id"])
                if key not in scored:
                    continue
                if found.setdefault(key, row["trace_id"]) != row["trace_id"]:
                    raise SpanTraceMapIntegrityError("a scored span is in two traces")
        if trace_identities is None:
            return {span: trace for (_, span), trace in found.items()}
        return {key: (key[0], trace) for key, trace in found.items()}

    def get_eval_config_ids_with_data(
        self,
        candidate_config_ids: Iterable[Any],
        *,
        window_days: int | None = None,
        timeout_ms: int | None = None,
    ) -> list[str]:
        """Those of the configs that have a live eval row. The eval table has no
        project: the caller names the configs of the project it may read."""
        ids = _ids(candidate_config_ids)
        if not ids:
            return []
        params: Row = {"config_ids": ids}
        since = ""
        if window_days:
            start = datetime.now(UTC) - timedelta(days=window_days)
            params["since_ns"] = to_ns(start)
            since = f"AND {_eval_time_sql('created_at')} >= {{since_ns:Int64}}"
        rows = self.run(
            "SELECT custom_eval_config_id AS config_id, count() AS stored "  # noqa: S608
            f"FROM {EVAL_TABLE} WHERE {EVAL_LIVE_PREDICATE} "
            f"AND custom_eval_config_id IN {{config_ids:Array(String)}} {since} "
            "GROUP BY custom_eval_config_id",
            params,
            timeout_ms=timeout_ms,
        ).data
        return sorted(str(row["config_id"]) for row in rows)

    def get_eval_detail(
        self,
        span_id: str,
        config_id: str,
        *,
        project_id: str,
        timeout_ms: int | None = None,
    ) -> Row | None:
        """The newest eval of a span by a config. ``None`` when the project does
        not hold exactly one live span with this id."""
        anchors = self.run(
            "SELECT trace_id, count() AS stored FROM spans "
            "WHERE project_id = {project_id:String} AND span_id = {span_id:String} "
            "AND is_deleted = 0 GROUP BY trace_id LIMIT 2",
            {"project_id": str(project_id), "span_id": str(span_id)},
            timeout_ms=timeout_ms,
        ).data
        if len(anchors) != 1:
            return None
        rows = self.run(
            "SELECT id, trace_id, output_float, output_bool, output_str_list, "  # noqa: S608
            "output_str, eval_explanation, error, error_message, output_metadata "
            f"FROM {EVAL_TABLE} WHERE {EVAL_LIVE_PREDICATE} "
            "AND observation_span_id = {span_id:String} "
            "AND custom_eval_config_id = {config_id:String} "
            "AND trace_id = {trace_id:String} AND target_type IN ('span', 'trace') "
            f"ORDER BY {_eval_time_sql('created_at')} DESC, "
            f"{_eval_time_sql('updated_at')} DESC, id DESC LIMIT 1",
            {
                "span_id": str(span_id),
                "config_id": str(config_id),
                "trace_id": str(anchors[0]["trace_id"]),
            },
            timeout_ms=timeout_ms,
        ).data
        if not rows:
            return None
        metadata = _json_value(rows[0]["output_metadata"], {})
        return {
            **rows[0],
            "output_metadata": metadata if isinstance(metadata, dict) else {},
        }

    def has_root_span(
        self,
        project_id: str,
        *,
        conversation: bool,
        since: datetime | None = None,
        timeout_ms: int | None = None,
    ) -> bool:
        """Whether the project has a live root that is, or is not, a voice call."""
        params: Row = {"project_id": str(project_id)}
        recent = ""
        if since is not None:
            params["since_ns"] = to_ns(since)
            recent = "AND start_ns >= {since_ns:Int64} "
        kind = "attributes['observation_type']"
        wanted = (
            f"{kind} = 'conversation'"
            if conversation
            else f"({kind} IS NULL OR {kind} != 'conversation')"
        )
        scope = f"project_id = {{project_id:String}} AND is_deleted = 0 {recent}AND {wanted}"
        arms = [f"{scope} AND {arm}" for arm in root_arms(scope)]
        return bool(
            self.run(
                union_sql("span_id", arms, "LIMIT 1"),
                params,
                timeout_ms=timeout_ms,
            ).data
        )

    def has_skill_load(
        self, project_id: str, filters: Sequence[Row], *, timeout_ms: int | None = None
    ) -> bool:
        """Whether a skill was loaded in the time the filters give."""
        start, end = BaseQueryBuilder.parse_time_range(list(filters))
        window = SkillEvidenceWindow.from_bounds(start, end, filters)
        loads = SkillLoadSource([project_id], window)
        return bool(
            self.run(
                f"SELECT trace_id FROM {loads.rows_sql()} AS every_load LIMIT 1",  # noqa: S608
                loads.params,
                timeout_ms=timeout_ms,
            ).data
        )

    def projects_holding_traces(
        self,
        project_ids: Iterable[Any],
        trace_ids: Iterable[Any],
        *,
        window: tuple[datetime, datetime] | None = None,
        timeout_ms: int | None = None,
    ) -> set[tuple[str, str]]:
        """``(project, trace)`` of each live trace among those asked for."""
        params: Row = {"project_ids": _ids(project_ids)}
        when = ""
        if window is not None:
            params["start_ns"], params["end_ns"] = map(to_ns, window)
            when = "AND start_ns >= {start_ns:Int64} AND start_ns < {end_ns:Int64} "
        held: set[tuple[str, str]] = set()
        for batch in batches(_ids(trace_ids), _ID_BATCH):
            for row in self.run(
                "SELECT project_id, trace_id, count() AS stored FROM spans "  # noqa: S608
                "WHERE project_id IN {project_ids:Array(String)} AND is_deleted = 0 "
                f"{when}AND trace_id IN {{trace_ids:Array(String)}} "
                "GROUP BY project_id, trace_id",
                {**params, "trace_ids": batch},
                timeout_ms=timeout_ms,
            ).data:
                held.add((str(row["project_id"]), str(row["trace_id"])))
        return held


def _ids(values: Iterable[Any] | None) -> list[str]:
    return list(dict.fromkeys(str(value) for value in values or () if value))


# -- filters -----------------------------------------------------------------------

# The metrics a graph can split by skill version.
SKILL_SPLIT_METRICS = frozenset(
    {"latency", "cost", "tokens", "total_tokens", "traffic", "error_rate"}
)
_SESSION_ID_COLUMNS = frozenset({"session", "session_id", "trace_session_id"})
_NATIVE_COLUMN_TYPES = frozenset({"", "NORMAL", "SYSTEM_METRIC"})
_CANONICAL_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


def is_native_session_id_filter(item: object) -> bool:
    """Whether a filter is on the session itself, not on an attribute that has
    the same name."""
    if not isinstance(item, dict) or _column_id(item) not in _SESSION_ID_COLUMNS:
        return False
    config = _filter_config(item)
    col_type = normalize_col_type(config.get("col_type") or config.get("colType"))
    return col_type.upper() in _NATIVE_COLUMN_TYPES


def parse_session_id_uuid(value: Any) -> str:
    """The session id in lower case, or a refusal the serializer shows."""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str) and _CANONICAL_UUID.fullmatch(value.strip()):
        return value.strip().lower()
    raise UnsupportedFilterShapeError("Session ID filter values must be valid UUIDs.")


VOICE_CALL_ROOT_FILTER: Row = {
    "column_id": "observation_type",
    "filter_config": {
        "col_type": "INTERNAL_ROOT_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "conversation",
    },
    # Requests cannot carry this key, so a request never names a root predicate.
    "_eval_task_trace_root": True,
}


def _internal_flag(column: str, wanted: bool) -> Row:
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "INTERNAL_ROOT_METRIC",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": wanted,
        },
        "_eval_task_trace_root": True,
    }


VOICE_CALL_SIMULATOR_EXCLUSION_FILTER = _internal_flag("simulator_call", False)
VOICE_CALL_SIMULATOR_ONLY_FILTER = _internal_flag("simulator_call", True)
TRACE_SIMULATION_EXCLUSION_FILTER = _internal_flag("simulation_marked", False)
TRACE_SIMULATION_ONLY_FILTER = _internal_flag("simulation_marked", True)

_TEXT_TYPES = frozenset({"text", "string", "categorical"})
_NEGATIVE_OPS = frozenset({"not_equals", "not_in", "not_contains", "not_between"})
_SHORT_OPS = {
    "is": "equals",
    "is_not": "not_equals",
    "gt": "greater_than",
    "gte": "greater_than_or_equal",
    "lt": "less_than",
    "lte": "less_than_or_equal",
}
_ORDER_SQL = {
    "greater_than": ">",
    "greater_than_or_equal": ">=",
    "less_than": "<",
    "less_than_or_equal": "<=",
}
# ``toTypeName`` of an attribute, by the type the filter names. The server gives
# a whole number the smallest type that holds it, also when ``3.0`` was sent.
_STORED_TYPES = {
    "text": "('String')",
    "number": (
        "('Float32', 'Float64', 'Int8', 'Int16', 'Int32', 'Int64', "
        "'UInt8', 'UInt16', 'UInt32', 'UInt64')"
    ),
    "boolean": "('Bool')",
}

# Filter column -> (expression over ``spans``, its type). The name of an added
# column is read from ``attributes``, where the server keeps it as well.
_TYPE_SQL = "attributes['observation_type']"
_TRACE_NAME_SQL = "if(ifNull(trace_name, '') = '', name, trace_name)"
_SPAN_COLUMNS: dict[str, tuple[str, str]] = {
    "id": ("span_id", "text"),
    "span_id": ("span_id", "text"),
    "trace_id": ("trace_id", "text"),
    "project_id": ("project_id", "text"),
    "session": ("trace_session_id", "text"),
    "session_id": ("trace_session_id", "text"),
    "trace_session_id": ("trace_session_id", "text"),
    "name": ("name", "text"),
    "span_name": ("name", "text"),
    "trace_name": (_TRACE_NAME_SQL, "text"),
    "service_name": ("attributes['service_name']", "text"),
    "model": ("model", "text"),
    "provider": ("provider", "text"),
    "status": ("status", "text"),
    "observation_type": (_TYPE_SQL, "text"),
    "span_kind": (_TYPE_SQL, "text"),
    "node_type": (_TYPE_SQL, "text"),
    "latency": ("duration_ms", "number"),
    "latency_ms": ("duration_ms", "number"),
    "avg_latency": ("duration_ms", "number"),
    "cost": ("cost_usd", "number"),
    "avg_cost": ("cost_usd", "number"),
    "tokens": ("total_tokens", "number"),
    "total_tokens": ("total_tokens", "number"),
    "prompt_tokens": ("input_tokens", "number"),
    "input_tokens": ("input_tokens", "number"),
    "completion_tokens": ("output_tokens", "number"),
    "output_tokens": ("output_tokens", "number"),
    "gen_ai.usage.total_tokens": ("total_tokens", "number"),
    "gen_ai.usage.prompt_tokens": ("input_tokens", "number"),
    "gen_ai.usage.input_tokens": ("input_tokens", "number"),
    "gen_ai.usage.completion_tokens": ("output_tokens", "number"),
    "gen_ai.usage.output_tokens": ("output_tokens", "number"),
    "llm.token_count.total": ("total_tokens", "number"),
    "llm.token_count.prompt": ("input_tokens", "number"),
    "llm.token_count.completion": ("output_tokens", "number"),
}
# On a trace list these are of any span of the trace; the others of its root.
_ANY_SPAN_COLUMNS = frozenset(
    {
        "span_id",
        "span_name",
        "service_name",
        "model",
        "provider",
        "observation_type",
        "span_kind",
        "node_type",
    }
)
# The columns whose trace-list cell is the sum over the trace's spans.
USAGE_COLUMNS = ("cost", "total_tokens", "prompt_tokens", "completion_tokens")
_USAGE_SQL = {
    "cost": "cost_usd",
    "total_tokens": "total_tokens",
    "prompt_tokens": "input_tokens",
    "completion_tokens": "output_tokens",
}
_USAGE_OF_EXPRESSION = {sql: name for name, sql in _USAGE_SQL.items()}
# A span whose usage counts elsewhere has a known price, of nothing.
_COUNTED_SQL = (
    "(attributes['fi.usage.contribution'] IS NULL "
    "OR attributes['fi.usage.contribution'] != 'none')"
)
_UNPRICED_SQL = f"(attributes['fi.cost.kind'] = 'unknown' AND {_COUNTED_SQL})"
_PRICED_SQL = (
    "(attributes['fi.cost.kind'] IS NULL OR attributes['fi.cost.kind'] != 'unknown' "
    "OR attributes['fi.usage.contribution'] = 'none')"
)
# A total sent without its input and output is stored as 0; the span shows the
# one its sender gave (``span_reader._total_tokens``).
_REPORTED_TOTAL_SQL = "attributes['gen_ai.usage.total_tokens']"
_STORED_TOTAL_SQL = (
    f"(total_tokens > 0 OR {_REPORTED_TOTAL_SQL} IS NULL "
    f"OR {_REPORTED_TOTAL_SQL} <= 0 OR attributes['fi.usage.contribution'] = 'none')"
)
# What a trace list can be sorted by, as SQL over its root.
_ROOT_SORTS = {
    **_USAGE_SQL,
    "total_tokens": (
        f"if(total_tokens = 0 AND {_COUNTED_SQL} AND {_REPORTED_TOTAL_SQL} > 0, "
        f"toFloat64({_REPORTED_TOTAL_SQL}), total_tokens)"
    ),
    "created_at": "start_ns",
    "start_time": "start_ns",
    "latency": "duration_ms",
    "latency_ms": "duration_ms",
    "name": _TRACE_NAME_SQL,
    "trace_name": _TRACE_NAME_SQL,
    "status": "status",
}


def usage_column(item: Mapping[str, Any]) -> str | None:
    """The usage column a filter leaf names, under any of its spellings."""
    config = _filter_config(dict(item))
    kind = str(config.get("col_type") or config.get("colType") or "NORMAL").upper()
    if kind not in ("NORMAL", "SYSTEM_METRIC"):
        return None
    expression, _ = _SPAN_COLUMNS.get(_column_id(dict(item)), ("", ""))
    return _USAGE_OF_EXPRESSION.get(expression)


class _Bind:
    """Names a value in ``params`` and returns its placeholder."""

    def __init__(self, params: Row) -> None:
        self.params = params

    def __call__(self, value: Any, kind: str = "String") -> str:
        name = f"vf_{len(self.params)}"
        self.params[name] = value
        return f"{{{name}:{kind}}}"

    def many(self, values: Iterable[Any], kind: str = "String") -> str:
        return self(list(values), f"Array({kind})")


@dataclass(frozen=True)
class _Leaf:
    """One filter. ``where`` is over ``spans``. When ``exact`` is set, the rows
    ``where`` leaves are tested again with it, over ``value`` as ``alias``."""

    where: str
    scope: str = "span"  # "root" or "any" on a trace list
    value: str = ""
    alias: str = ""
    exact: str = ""
    # The trace matches when none of its spans does.
    absent: bool = False
    # The same test as ``where``, over ``span_search_index``.
    indexed: str = ""


class _TraceSet(str):
    """The test whether a row's trace is, or with ``negate`` is not, one that
    ``relation`` selects. As text it is that test; next to a relation of rows
    the set is joined, since ``IN`` there walks the set for every row."""

    columns: str
    relation: str
    negate: bool

    @classmethod
    def of(cls, columns: str, relation: str, *, negate: bool = False) -> _TraceSet:
        key = f"({columns})" if "," in columns else columns
        made = cls(f"{key} {'NOT IN' if negate else 'IN'} ({relation})")
        made.columns, made.relation, made.negate = columns, relation, negate
        return made


def _kept_rows(rows: str, names: str, members: Iterable[str]) -> str:
    """``names`` of ``rows``, a statement, that meet every one of ``members``."""
    joins, tests = "", []
    for number, member in enumerate(members):
        if not isinstance(member, _TraceSet):
            tests.append(member)
            continue
        columns = member.columns.split(", ")
        keys = ", ".join(f"{name} AS of_{name}" for name in columns)
        same = " AND ".join(
            f"set_{number}.of_{name} = listed.{name}" for name in columns
        )
        joins += (
            f" {'LEFT ANTI' if member.negate else 'INNER'} JOIN "  # noqa: S608
            f"(SELECT {keys} FROM ({member.relation}) AS every_{number} "
            f"GROUP BY {', '.join(f'of_{name}' for name in columns)}) "
            f"AS set_{number} ON {same}"
        )
    shown = ", ".join(f"listed.{name} AS {name}" for name in names.split(", "))
    where = f" WHERE {_all(tests)}" if tests else ""
    return f"SELECT {shown} FROM ({rows}) AS listed{joins}{where}"  # noqa: S608


def _finite(value: Any) -> float:
    if isinstance(value, bool):
        raise UnsupportedFilterShapeError("number values must be finite numbers")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise UnsupportedFilterShapeError(
            "number values must be finite numbers"
        ) from exc
    if not math.isfinite(number):
        raise UnsupportedFilterShapeError("number values must be finite numbers")
    return number


def _boolean(value: Any) -> bool:
    if not isinstance(value, bool):
        raise UnsupportedFilterShapeError("boolean values must be booleans")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise UnsupportedFilterShapeError("text values must be strings")
    return value


_NUMBER_TEXT = re.compile(r"[-+0-9.e]*", re.IGNORECASE)


def _in_a_scalar(text: str) -> bool:
    """Whether the text of a number or of a yes or no can hold this one. The
    server compares those as text too."""
    return bool(_NUMBER_TEXT.fullmatch(text)) or any(
        text.lower() in word for word in ("true", "false", "nan", "inf", "-inf")
    )


_COERCE: dict[str, tuple[Callable[[Any], Any], str]] = {
    "text": (_text, "String"),
    "number": (_finite, "Float64"),
    "boolean": (_boolean, "Bool"),
}


def _operands(op: str, raw: Any, kind: str) -> list[Any]:
    """The values of a filter, checked. ``""`` is a value of a text equality."""
    blank_ok = kind == "text" and op in {"equals", "not_equals", "in", "not_in"}
    values = raw if op in {"in", "not_in", "between", "not_between"} else [raw]
    if not isinstance(values, list) or not values:
        raise UnsupportedFilterShapeError(f"{op} requires values")
    if op in {"between", "not_between"} and len(values) != 2:
        raise UnsupportedFilterShapeError(f"{op} requires two values")
    if any(value is None or (value == "" and not blank_ok) for value in values):
        raise UnsupportedFilterShapeError(f"{op} requires a value")
    coerce, _ = _COERCE[kind]
    return [coerce(value) for value in values]


# A bare column or attribute. ``ILIKE`` keeps the read of one columnar, where
# ``lowerUTF8`` around it reads every span whole (4 ms against 5 s).
_BARE = re.compile(r"\w+|attributes\[[^\[\]]*\]")
# More patterns than this in one test are compared as a list instead.
_MAX_PATTERNS = 16


def _number_sql(value: float, bind: _Bind) -> str:
    if is_large_number(value):
        return large_number_sql(value, lambda part: bind(part, "Float64"))
    return bind(value, "Float64")


def _numbers_sql(values: Sequence[float], bind: _Bind) -> str:
    if not any(map(is_large_number, values)):
        return bind.many(values, "Float64")
    return f"[{', '.join(_number_sql(value, bind) for value in values)}]"


def _pattern(op: str, value: str) -> str:
    """The ``ILIKE`` pattern of a text: its own ``%`` and ``_`` stay plain."""
    for special in ("\\", "%", "_"):
        value = value.replace(special, "\\" + special)
    before = "%" if op in {"contains", "not_contains", "ends_with"} else ""
    after = "%" if op in {"contains", "not_contains", "starts_with"} else ""
    return f"{before}{value}{after}"


def _indexed_text_sql(column: str, needle: str, word: str, bind: _Bind) -> str:
    """Whether a column of ``span_search_index`` contains ``needle``, by ``LIKE``
    or ``ILIKE``: the same answer as ``positionUTF8`` over the text itself.

    A pattern with an escaped wildcard does not use the text index, 700 ms instead
    of 13 for 250,000 spans. So the longest part without one is asked first: a
    text with the whole needle has it too."""
    whole = f"{column} {word} {bind(_pattern('contains', needle))}"
    part = max(re.split(r"[\\%_]", needle), key=len)
    if not part or part == needle:
        return whole
    return f"({column} {word} {bind(_pattern('contains', part))} AND {whole})"


def _folded_sql(
    expression: str, op: str, values: Sequence[str], bind: _Bind
) -> str | None:
    """A text test without case on a bare expression, ``None`` when it needs
    the slower form."""
    if not _BARE.fullmatch(expression) or len(values) > _MAX_PATTERNS:
        return None
    negative = op in _NEGATIVE_OPS
    word, joint = ("NOT ILIKE", " AND ") if negative else ("ILIKE", " OR ")
    tests = [f"{expression} {word} {bind(_pattern(op, value))}" for value in values]
    return tests[0] if len(tests) == 1 else f"({joint.join(tests)})"


def _compare(
    expression: str, op: str, raw: Any, kind: str, bind: _Bind, *, fold: bool = True
) -> str:
    """``expression op value``. A NULL matches no operator, a negative one
    included: a row without the value is not a row with another value."""
    values = _operands(op, raw, kind)
    _, bound = _COERCE[kind]
    if kind == "number":

        def one(value: Any) -> str:
            return _number_sql(value, bind)

    else:

        def one(value: Any) -> str:
            return bind(value, bound)

    if op in {"contains", "not_contains", "starts_with", "ends_with"}:
        if kind != "text":
            raise UnsupportedFilterShapeError("text operation requires text")
        if fold and (folded := _folded_sql(expression, op, values, bind)):
            return folded
        needle = bind(values[0].lower() if fold else values[0])
        text = f"lowerUTF8({expression})" if fold else expression
        if op == "starts_with":
            return f"startsWith({text}, {needle})"
        if op == "ends_with":
            return f"endsWith({text}, {needle})"
        found = f"positionUTF8({text}, {needle})"
        return f"{found} = 0" if op == "not_contains" else f"{found} > 0"
    if op in {"between", "not_between"}:
        low, high = one(values[0]), one(values[1])
        if op == "between":
            return f"({expression} >= {low} AND {expression} <= {high})"
        return f"({expression} < {low} OR {expression} > {high})"
    if op in {"equals", "not_equals", "in", "not_in"}:
        if kind == "text" and fold:
            lowered = [value.lower() for value in values]
            # Digits and most ids have no case: leave the read on its fast path.
            cased = any(value != value.upper() for value in lowered)
            if cased and (folded := _folded_sql(expression, op, values, bind)):
                return folded
            values = lowered if cased else values
            expression = f"lowerUTF8({expression})" if cased else expression
        if op in {"in", "not_in"}:
            word = "NOT IN" if op == "not_in" else "IN"
            listed = (
                _numbers_sql(values, bind)
                if kind == "number"
                else bind.many(values, bound)
            )
            return f"{expression} {word} {listed}"
        sign = "!=" if op == "not_equals" else "="
        return f"{expression} {sign} {one(values[0])}"
    if op in _ORDER_SQL:
        return f"{expression} {_ORDER_SQL[op]} {one(values[0])}"
    raise UnsupportedFilterShapeError(f"unsupported operation {op!r}")


# A bare JSON scalar is not decoded by ``JSONExtractString``; a member is.
def _json_item_text(item: str) -> str:
    return f"JSONExtractString(concat('{{\"v\":', {item}, '}}'), 'v')"


def _json_item_number(item: str) -> str:
    return f"JSONExtractFloat(concat('{{\"v\":', {item}, '}}'), 'v')"


_JSON_NUMBERS = "('Int64', 'UInt64', 'Double')"


def _json_scalar_equals(item: str, value: Any, bind: _Bind) -> str:
    """Whether the JSON text ``item`` is this scalar, of the same JSON type. A
    browser has one number type, so ``1`` and ``1.0`` are the same."""
    if isinstance(value, bool):
        return f"{item} = '{'true' if value else 'false'}'"
    if isinstance(value, (int, float)):
        number = bind(_finite(value), "Float64")
        return (
            f"(JSONType({item}) IN {_JSON_NUMBERS} "
            f"AND {_json_item_number(item)} = {number})"
        )
    if isinstance(value, str) and value:
        return f"(JSONType({item}) = 'String' AND {_json_item_text(item)} = {bind(value)})"
    raise UnsupportedFilterShapeError("a JSON filter needs non-empty scalar values")


def _tag_names_sql(tags: str, values: Sequence[Any], bind: _Bind) -> str:
    """A fast test that every tag list with one of ``values`` meets: its text
    has the name in quotes. ``""`` when JSON can spell a value in several ways."""
    if not all(isinstance(v, str) and _PLAIN_TAG.fullmatch(v) for v in values):
        return ""
    patterns = [bind(_pattern("contains", f'"{value}"')) for value in values]
    tests = [f"{tags} LIKE {pattern}" for pattern in patterns]
    return f"({' OR '.join(tests)})"


# Letters, digits and signs no JSON writer escapes.
_PLAIN_TAG = re.compile(r"[A-Za-z0-9 _.:,;=+*#@!?()\[\]{}|~^$%-]+")


def _tag_match(tags: str, values: Sequence[Any], bind: _Bind) -> str:
    """Whether a stored tag list holds one of ``values``. A saved tag may be a
    ``{name, color}`` object: it matches by its name, never by its colour."""
    if not values:
        raise UnsupportedFilterShapeError("a tag filter needs a value")
    tests = [_json_scalar_equals("item", value, bind) for value in values]
    names = [value for value in values if isinstance(value, str)]
    if names:
        tests.append(
            "(JSONType(item) = 'Object' AND JSONExtractString(item, 'name') "
            f"IN {bind.many(names)})"
        )
    return f"arrayExists(item -> ({' OR '.join(tests)}), JSONExtractArrayRaw({tags}))"


# -- voice metrics -------------------------------------------------------------------


def _attr(key: str) -> str:
    """An attribute whose name is ours."""
    return f"attributes[{text_literal(key)}]"


def _attr_number(key: str) -> str:
    return f"toFloat64OrNull(toString({_attr(key)}))"


def _attr_text(key: str) -> str:
    return f"nullIf(toString({_attr(key)}), '')"


_PROVIDERS_SQL = ", ".join(text_literal(str(p.value)) for p in VOICE_CALL_PROVIDERS)
_VOICE_PROVIDER_SQL = (
    f"multiIf(lowerUTF8(provider) IN ({_PROVIDERS_SQL}), lowerUTF8(provider), "
    f"lowerUTF8(toString({_attr('gen_ai.system')})) IN ({_PROVIDERS_SQL}), "
    f"lowerUTF8(toString({_attr('gen_ai.system')})), 'vapi')"
)
# The provider's payload: an object, or its text.
_RAW_LOG_SQL = (
    "if(JSONType(attributes_extra, 'raw_log') = 'Object', "
    "JSONExtractRaw(attributes_extra, 'raw_log'), "
    f"ifNull(toString({_attr('raw_log')}), ''))"
)
_HAS_RAW_LOG_SQL = f"({_RAW_LOG_SQL} NOT IN ('', '{{}}', 'null', '\"\"'))"


def _raw_text(*path: str) -> str:
    keys = ", ".join(map(text_literal, path))
    return f"nullIf(JSONExtractString({_RAW_LOG_SQL}, {keys}), '')"


def _raw_number(*path: str) -> str:
    keys = ", ".join(map(text_literal, path))
    return (
        f"if(JSONType({_RAW_LOG_SQL}, {keys}) IN {_JSON_NUMBERS}, "
        f"JSONExtractFloat({_RAW_LOG_SQL}, {keys}), "
        f"toFloat64OrNull(JSONExtractString({_RAW_LOG_SQL}, {keys})))"
    )


def _public_status(expression: str) -> str:
    """One provider's call status in the five words the call list shows."""
    word = f"lowerUTF8(trimBoth({expression}))"
    return (
        f"multiIf({expression} IS NULL, NULL, "
        f"{word} IN ('ended', 'done', 'complete', 'completed', 'success', "
        f"'succeeded', 'ok'), 'completed', "
        f"{word} IN ('failed', 'failure', 'error', 'errored'), 'failed', "
        f"{word} IN ('dropped', 'cancelled', 'canceled', 'aborted', 'hung-up', "
        f"'hung_up'), 'dropped', "
        f"{word} IN ('not-connected', 'not_connected', 'no-answer', 'no_answer', "
        f"'unanswered', 'busy'), 'not-connected', 'in-progress')"
    )


def _call_link_sql() -> str:
    """The simulation call a span names, in each place a writer leaves it: an
    attribute, the metadata (text in ``attributes``), and an object the collector
    was sent (in ``attributes_extra``). In the order the views read it."""
    from tracer.services.simulation_recordings import SIMULATOR_CALL_EXECUTION_KEYS

    keys = list(map(text_literal, SIMULATOR_CALL_EXECUTION_KEYS))
    metadata = f"ifNull(toString({_attr('metadata')}), '')"
    places = [
        *map(_attr_text, SIMULATOR_CALL_EXECUTION_KEYS),
        *(f"nullIf(JSONExtractString({metadata}, {key}), '')" for key in keys),
        *(
            f"nullIf(JSONExtractString(attributes_extra, 'metadata', {key}), '')"
            for key in keys
        ),
        *(
            f"nullIf(JSONExtractString({source}'fi', 'simulator', {key}), '')"
            for source in (
                "attributes_extra, ",
                f"{metadata}, ",
                "attributes_extra, 'metadata', ",
            )
            for key in ("'call_execution_id'", "'callExecutionId'")
        ),
    ]
    return f"coalesce({', '.join(places)})"


_CALL_LINK_SQL = _call_link_sql()
_RETELL = f"{_VOICE_PROVIDER_SQL} = 'retell'"
_VAPI = f"{_VOICE_PROVIDER_SQL} = 'vapi'"
_ELEVEN_LABS = f"{_VOICE_PROVIDER_SQL} = 'eleven_labs'"
_BLAND = f"{_VOICE_PROVIDER_SQL} = 'bland'"
_TWILIO = f"{_VOICE_PROVIDER_SQL} = 'twilio'"
_STORED_REASON = _attr_text("ended_reason")
_TALK_RATIO = _attr_number("call.talk_ratio")
_AGENT_SHARE = f"{_TALK_RATIO} / ({_TALK_RATIO} + 1) * 100"

_CALL_LINK_COLUMNS = frozenset({"call_execution_id", "fi.simulator.call_execution_id"})

# What the call list shows of a call's root, computed from the same payload.
VOICE_TEXT_METRICS = {
    "call_status": (
        f"multiIf(NOT {_HAS_RAW_LOG_SQL}, "
        f"ifNull({_public_status(_attr_text('call.status'))}, 'completed'), "
        f"{_RETELL}, ifNull({_public_status(_raw_text('call_status'))}, 'in-progress'), "
        f"{_VAPI}, if({_raw_text('status')} = 'ended', 'completed', 'in-progress'), "
        f"{_public_status(_raw_text('status'))})"
    ),
    "call_id": (
        f"multiIf(NOT {_HAS_RAW_LOG_SQL}, "
        f"{_CALL_LINK_SQL}, "
        f"{_RETELL} OR {_BLAND}, {_raw_text('call_id')}, "
        f"{_ELEVEN_LABS}, {_raw_text('conversation_id')}, "
        f"{_TWILIO}, {_raw_text('sid')}, {_raw_text('id')})"
    ),
    "call_type": (
        f"multiIf(NOT {_HAS_RAW_LOG_SQL}, {_attr_text('call_type')}, "
        f"{_RETELL}, {_raw_text('direction')}, "
        f"{_VAPI}, if({_raw_text('type')} = 'inboundPhoneCall', 'inbound', 'outbound'), "
        "NULL)"
    ),
    "ended_reason": (
        f"multiIf(NOT {_HAS_RAW_LOG_SQL}, {_STORED_REASON}, "
        f"{_RETELL}, ifNull({_raw_text('disconnection_reason')}, {_STORED_REASON}), "
        f"{_VAPI}, ifNull({_raw_text('endedReason')}, {_STORED_REASON}), "
        f"{_STORED_REASON})"
    ),
}
VOICE_NUMBER_METRICS = {
    "cost_cents": (
        f"multiIf(NOT {_HAS_RAW_LOG_SQL}, ifNull({_attr_number('combined_cost')}, "
        f"{_attr_number('cost_breakdown.total')} * 100), "
        f"{_RETELL}, {_raw_number('call_cost', 'combined_cost')}, "
        f"{_ELEVEN_LABS}, {_raw_number('metadata', 'cost')}, "
        f"{_BLAND}, {_raw_number('price')} * 100, "
        f"{_TWILIO}, abs({_raw_number('price')}) * 100, "
        f"{_raw_number('cost')} * 100)"
    ),
    "duration": (
        f"multiIf({_attr('call.duration')} IS NOT NULL, "
        f"floor({_attr_number('call.duration')}), "
        f"NOT {_HAS_RAW_LOG_SQL} AND end_ns IS NOT NULL, "
        "floor(greatest(0, end_ns - start_ns) / 1000000000), NULL)"
    ),
    "turn_count": f"round({_attr_number('call.total_turns')})",
    "talk_ratio": f"if({_TALK_RATIO} >= 0, round({_AGENT_SHARE}), NULL)",
    "agent_talk_percentage": f"if({_TALK_RATIO} >= 0, round({_AGENT_SHARE}, 2), NULL)",
    "avg_agent_latency_ms": f"round({_attr_number('avg_agent_latency_ms')})",
    "bot_wpm": f"round({_attr_number('call.bot_wpm')})",
    "user_wpm": f"round({_attr_number('call.user_wpm')})",
    "user_interruption_count": f"round({_attr_number('user_interruption_count')})",
    "ai_interruption_count": f"round({_attr_number('ai_interruption_count')})",
}
# Read on any span of a trace, as the sender wrote them.
_ANY_SPAN_VOICE_NUMBERS = {
    "user_interruption_rate": _attr_number("user_interruption_rate"),
    "ai_interruption_rate": _attr_number("ai_interruption_rate"),
    "agent_latency": f"round({_attr_number('avg_agent_latency_ms')})",
    "ai_interruptions": f"round({_attr_number('ai_interruption_count')})",
    "user_interruptions": f"round({_attr_number('user_interruption_count')})",
    "stop_time_after_interruption": _attr_number("avg_stop_time_after_interruption_ms"),
    "llm_cost": _attr_number("cost_breakdown.llm"),
    "stt_cost": _attr_number("cost_breakdown.stt"),
    "tts_cost": _attr_number("cost_breakdown.tts"),
    "total_cost": _attr_number("cost_breakdown.total"),
    "customer_cost": _attr_number("cost_breakdown.total"),
    "llm_latency": _attr_number("modelLatencyAverage"),
    "stt_latency": _attr_number("transcriberLatencyAverage"),
    "tts_latency": _attr_number("voiceLatencyAverage"),
    "response_time": _attr_number("turnLatencyAverage"),
}


def _prompt_metrics() -> dict[str, str]:
    from tracer.utils.semantic_conventions import AttributeAliases

    names = (
        *AttributeAliases.PROMPT_TEMPLATE_NAME,
        *AttributeAliases.PROMPT_NAME,
        "prompt.name",
        "fi.prompt.name",
        "prompt_template_name",
        "langfuse.observation.prompt.name",
        "prompt_name",
    )
    versions = (
        *AttributeAliases.PROMPT_TEMPLATE_VERSION,
        "llm.prompt_template.version",
        "prompt.version",
        "fi.prompt.version",
        "prompt_template_version",
        "langfuse.observation.prompt.version",
    )
    # ``prompt_version`` is a column of ``spans`` too, the id of a linked prompt.
    # The Python writer keeps the sender's own value of that name among the
    # overflow, the collector where every attribute is.
    sent_version = "nullIf(JSONExtractString(attributes_extra, 'prompt_version'), '')"
    version_texts = [
        *map(_attr_text, dict.fromkeys(versions)),
        sent_version,
        _attr_text("prompt_version"),
    ]
    return {
        "prompt_name": f"coalesce({', '.join(map(_attr_text, dict.fromkeys(names)))})",
        "prompt_version": f"coalesce({', '.join(version_texts)})",
    }


def simulator_call_sql(bind: _Bind) -> str:
    """Whether a call's root came from a simulator: it carries a simulation mark,
    or a configured simulator number is on the caller's side."""
    from tracer.services.simulation_visibility import marked_row_sql
    from tracer.services.simulator_phones import (
        SIMULATOR_PHONE_NUMBERS,
        all_simulator_phone_numbers,
    )

    phones = all_simulator_phone_numbers(SIMULATOR_PHONE_NUMBERS)
    if not phones:
        return marked_row_sql()
    numbers = bind.many(phones)

    def one_of(*paths: tuple[str, ...]) -> str:
        return " OR ".join(
            f"ifNull({_raw_text(*path)}, '') IN {numbers}" for path in paths
        )

    return (
        f"({marked_row_sql()} "
        f"OR ({_VAPI} AND ({one_of(('customer', 'number'))})) "
        f"OR ({_RETELL} AND ({one_of(('from_number',), ('to_number',))})) "
        f"OR (({_BLAND} OR {_TWILIO}) AND ({one_of(('from',), ('to',))})))"
    )


# -- eval and score filters ------------------------------------------------------------


class EvalFilterMetadata(NamedTuple):
    """The configs an eval filter names, and what their outputs are."""

    config_ids: tuple[str, ...]
    output_type: str


def resolve_eval_filter_metadata(
    eval_id: str, project_ids: Sequence[str]
) -> EvalFilterMetadata:
    """``eval_id`` is a config, or, in older saved filters, a template. An id
    that names neither in these projects has no config: it matches nothing."""
    from django.core.exceptions import ValidationError

    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig

    config_ids: tuple[str, ...] = ()
    output_type = "SCORE"
    try:
        configs = CustomEvalConfig.objects.filter(id=eval_id, deleted=False)
        if not configs.exists():
            configs = CustomEvalConfig.objects.filter(
                eval_template_id=eval_id, deleted=False
            )
        configs = configs.filter(project_id__in=list(project_ids))
        rows = list(configs.values_list("id", "eval_template_id"))
        config_ids = tuple(str(config) for config, _ in rows)
        template = (
            EvalTemplate.no_workspace_objects.filter(
                id=rows[0][1] if rows else eval_id, deleted=False
            )
            .values("config")
            .first()
        )
        if template and isinstance(template.get("config"), dict):
            named = str(template["config"].get("output") or "")
            named = named.upper().replace("/", "_").replace(" ", "_")
            if named in ("PASS_FAIL", "CHOICE", "CHOICES", "SCORE"):
                output_type = named
    except (TypeError, ValueError, ValidationError):
        config_ids = ()
    return EvalFilterMetadata(config_ids, output_type)


_COMPLETED_SQL = (
    "NOT ifNull(error, false) AND ifNull(output_str, '') != 'ERROR' "
    "AND ifNull(status, '') NOT IN ('pending', 'running', 'skipped', 'errored')"
)
_CHOICES_SQL = "JSONExtractArrayRaw(ifNull(output_str_list, '[]'))"
_HAS_CHOICE_SQL = f"(length({_CHOICES_SQL}) > 0 OR ifNull(output_str, '') != '')"
_PASSED_SQL = "ifNull(output_bool, output_float >= 0.5)"


def _eval_value_sql(
    output_type: str, op: str, raw: Any, bind: _Bind
) -> tuple[str, bool]:
    """``(predicate over one completed eval row, whether it asks for absence)``."""
    values = list(raw) if isinstance(raw, (list, tuple)) else [raw]
    values = [value for value in values if value not in (None, "")]
    if op in {"is_null", "is_not_null"}:
        held = {
            "PASS_FAIL": f"{_PASSED_SQL} IS NOT NULL",
            "CHOICE": _HAS_CHOICE_SQL,
            "CHOICES": _HAS_CHOICE_SQL,
        }.get(output_type, "output_float IS NOT NULL")
        return held, op == "is_null"
    negative = op in _NEGATIVE_OPS
    if output_type == "PASS_FAIL":
        words = {str(value).strip().lower() for value in values}
        wanted = []
        if words & {"passed", "pass", "true", "1"}:
            wanted.append(f"{_PASSED_SQL} = true")
        if words & {"failed", "fail", "false", "0"}:
            wanted.append(f"{_PASSED_SQL} = false")
        if not wanted:
            return "0 = 1", False
        matched = f"({' OR '.join(wanted)})"
        if negative:
            matched = f"({_PASSED_SQL} IS NOT NULL AND NOT {matched})"
        return matched, False
    if output_type in ("CHOICE", "CHOICES"):
        if not values:
            return ("1 = 1" if negative else "0 = 1"), False
        tests = []
        for value in map(str, values):
            if op in {"contains", "not_contains", "starts_with", "ends_with"}:
                positive = "contains" if op == "not_contains" else op
                item = _compare(_json_item_text("x"), positive, value, "text", bind)
                bare = _compare("output_str", positive, value, "text", bind)
            else:
                label = bind(value)
                item = f"{_json_item_text('x')} = {label}"
                bare = f"output_str = {label}"
            tests.append(
                f"(arrayExists(x -> {item}, {_CHOICES_SQL}) OR ifNull({bare}, false))"
            )
        matched = f"({' OR '.join(tests)})"
        if negative:
            matched = f"({_HAS_CHOICE_SQL} AND NOT {matched})"
        return matched, False
    # A score is shown as 0-100 and stored as 0-1.
    try:
        scaled = [_finite(value) / 100.0 for value in values]
    except UnsupportedFilterShapeError:
        return "0 = 1", False
    if op in {"in", "not_in", "between", "not_between"}:
        operand: Any = scaled
    else:
        operand = scaled[0] if scaled else None
    if not scaled or (op in {"between", "not_between"} and len(scaled) != 2):
        return "0 = 1", False
    return _compare("output_float", op, operand, "number", bind), False


def _score_answer_sql(kind: str) -> tuple[str, str]:
    """The answer in a stored score, and whether it holds one, in every shape a
    writer leaves: ``{"rating": 4}``, ``{"value": "4"}`` and a bare ``4``."""
    from tracer.utils.score_filter import SCORE_ANSWER_KEYS_BY_TYPE

    arms = "".join(
        f"JSONHas(value, {name}), JSONExtractRaw(value, {name}), "
        for name in map(text_literal, SCORE_ANSWER_KEYS_BY_TYPE[kind])
    )
    held = f"if(JSONType(value) = 'Object', multiIf({arms}''), value)"
    text = f"if(JSONType({held}) = 'String', {_json_item_text(held)}, '')"
    if kind == "number":
        number = (
            f"if(JSONType({held}) IN {_JSON_NUMBERS}, {_json_item_number(held)}, "
            f"toFloat64OrNull(trimBoth({text})))"
        )
        return number, f"{number} IS NOT NULL"
    if kind == "thumbs":
        word = f"if(JSONType({held}) = 'Bool', {held}, lowerUTF8(trimBoth({text})))"
        vote = (
            f"multiIf({word} IN ('up', 'true', '1'), 'up', "
            f"{word} IN ('down', 'false', '0'), 'down', '')"
        )
        return vote, f"{vote} != ''"
    if kind == "text":
        return text, f"trimBoth({text}) != ''"
    chosen = (
        f"arrayFilter(x -> trimBoth(x) != '', if(JSONType({held}) = 'Array', "
        f"arrayMap(x -> if(JSONType(x) = 'String', {_json_item_text('x')}, x), "
        f"JSONExtractArrayRaw({held})), [{text}]))"
    )
    return chosen, f"length({chosen}) > 0"


_VOTES = {
    "true": "up",
    "false": "down",
    "up": "up",
    "down": "down",
    "thumbs up": "up",
    "thumbs down": "down",
    "thumbs_up": "up",
    "thumbs_down": "down",
}


def _asked_choices(raw: Any) -> list[str]:
    """The categories or annotators of a filter, every one checked as sent."""
    from tracer.utils.score_filter import checked_choices

    try:
        return checked_choices(raw)
    except ValueError as exc:
        raise UnsupportedFilterShapeError(str(exc)) from exc


def _asked_annotators(raw: Any) -> list[str]:
    """The annotator UUIDs of a filter, every one checked and canonicalized."""
    from tracer.utils.score_filter import checked_annotators

    try:
        return checked_annotators(raw)
    except ValueError as exc:
        raise UnsupportedFilterShapeError(str(exc)) from exc


def _score_value_sql(kind: str, op: str, raw: Any, bind: _Bind) -> str:
    """One stored score that meets a filter on its answer. Its answer is read as
    the lists show it, in every shape a writer leaves."""
    if kind == "score":
        return _score_parts_sql(op, raw, bind)
    kind = {"boolean": "thumbs", "array": "categorical"}.get(kind, kind)
    if kind not in {"number", "thumbs", "text", "categorical"}:
        raise UnsupportedFilterShapeError(f"unsupported annotation filter {kind!r}")
    answer, held = _score_answer_sql(kind)
    if op == "is_not_null":
        return held
    if kind in {"number", "text"}:
        return f"({held} AND {_compare(answer, op, raw, kind, bind)})"
    values = list(raw) if isinstance(raw, (list, tuple)) else [raw]
    if not values:
        raise UnsupportedFilterShapeError("an annotation filter needs a value")
    if kind == "thumbs":
        votes = [_VOTES.get(str(value).strip().lower()) for value in values]
        if None in votes or op not in {"equals", "not_equals", "in", "not_in"}:
            raise UnsupportedFilterShapeError("invalid annotation thumbs filter")
        word = "NOT IN" if op in _NEGATIVE_OPS else "IN"
        return f"({held} AND {answer} {word} {bind.many(votes)})"
    if op not in {"equals", "in", "contains", "not_equals", "not_in", "not_contains"}:
        raise UnsupportedFilterShapeError("unsupported annotation choice operation")
    matched = f"arrayExists(x -> x IN {bind.many(_asked_choices(raw))}, {answer})"
    return f"({held} AND {'NOT ' if op in _NEGATIVE_OPS else ''}{matched})"


def _score_parts_sql(op: str, raw: Any, bind: _Bind) -> str:
    """One score that meets every part. The parts are of one row: "a 1 by this
    person" is not a 1 by somebody else and a 5 by them."""
    from tracer.utils.score_filter import parse_score_filter_value

    if op != "equals":
        raise UnsupportedFilterShapeError("unsupported annotation score operation")
    try:
        parts = parse_score_filter_value(raw)
    except ValueError as exc:
        raise UnsupportedFilterShapeError(f"invalid score filter: {exc}") from exc
    tests = [
        _score_value_sql(
            condition["filter_type"],
            normalize_filter_op(condition["filter_op"]) or "equals",
            condition["filter_value"],
            bind,
        )
        for condition in parts.get("answer", ())
    ]
    for name, sign in (("scored_from", ">="), ("scored_to", "<")):
        if name in parts:
            instant = bind(to_ns(parts[name]), "Int64")
            tests.append(f"{_eval_time_sql('created_at')} {sign} {instant}")
    tests.extend(
        f"{name} = {bind(str(parts[name]))}"
        for name in ("source_type", "score_source")
        if name in parts
    )
    if "annotator_id" in parts:
        annotator = parts["annotator_id"]
        tests.append(
            "ifNull(annotator_id, '') = ''"
            if annotator is None
            else f"annotator_id = {bind(str(annotator))}"
        )
    return f"({' AND '.join(tests)})" if tests else "1 = 1"


# What names one span: its id alone can be in two traces.
_SPAN_IDENTITY = "project_id, trace_id, span_id"
# A start no span has: a read from here on reads nothing.
_NEVER_NS = 9_000_000_000_000_000_000
# More projects than this and an unstamped score is not looked up.
_MAX_ORGANIZATION_PROJECTS = 5_000


def unstamped_score_scope(project_ids: Iterable[Any]) -> UnstampedScores | None:
    """The scope for the projects a request may read, ``None`` when they are not
    of one organization: then a score that names no project is not shown."""
    from tracer.models.project import Project

    wanted = _ids(project_ids)
    projects = Project.no_workspace_objects.filter(deleted=False)
    organizations = {
        str(value)
        for value in projects.filter(id__in=wanted).values_list(
            "organization_id", flat=True
        )
        if value
    }
    if len(organizations) != 1:
        return None
    (organization_id,) = organizations
    # Also the deleted ones: their spans can still be there.
    every = Project._base_manager.filter(organization_id=organization_id)
    ids = every.values_list("id", flat=True)[: _MAX_ORGANIZATION_PROJECTS + 1]
    held = tuple(str(value) for value in ids)
    if len(held) > _MAX_ORGANIZATION_PROJECTS or not set(wanted) <= set(held):
        return None
    return UnstampedScores(organization_id, held)


# -- the filter compiler ---------------------------------------------------------------

_USER_COLUMNS = {
    "user": "user_id",
    "user_id": "user_id",
    "user_id_type": "user_id_type",
    "user_id_hash": "user_id_hash",
    "end_user_id": "end_user_id",
}
_TAG_OPS = {
    "equals": "contains",
    "in": "contains",
    "not_equals": "not_contains",
    "not_in": "not_contains",
}


def _meta_flag(name: str, op: str, raw: Any) -> bool | None:
    """What a yes/no filter asks for; ``None`` when every row has the flag."""
    if op == "is_not_null":
        return None
    if op not in {"equals", "not_equals"}:
        raise UnsupportedFilterShapeError(f"{name} supports only equals and not_equals")
    if isinstance(raw, str) and raw.strip().lower() in {"true", "false"}:
        raw = raw.strip().lower() == "true"
    if not isinstance(raw, bool):
        raise UnsupportedFilterShapeError(f"{name} requires a boolean value")
    return raw if op == "equals" else not raw


class ViewFilterCompiler:
    """The filters of a list request as predicates over ``spans``.

    ``grain`` is ``span`` or ``trace``. On a trace list a filter is of the root,
    or of any span of the trace: then each filter may be met by another span.
    """

    def __init__(self, builder: _ViewListBuilder) -> None:
        self.builder = builder
        self.trace_grain = builder.GRAIN == "trace"
        self.bind = _Bind(builder.params)
        self.leaves: list[_Leaf] = []
        # Predicates over the identity of the listed row.
        self.members: list[str] = []

    # -- relations of the listed row ----------------------------------------------

    @property
    def _trace_key(self) -> str:
        return "(project_id, trace_id)" if self.builder.project_ids else "trace_id"

    @property
    def _trace_columns(self) -> str:
        return "project_id, trace_id" if self.builder.project_ids else "trace_id"

    def _in_traces(self, relation: str, *, negate: bool = False) -> str:
        """``relation`` selects ``_trace_columns`` that are never NULL."""
        return _TraceSet.of(self._trace_columns, relation, negate=negate)

    def _spans(self, where: str) -> str:
        """The traces with a live span that matches, near the request window."""
        return (
            f"SELECT {self._trace_columns} FROM spans "  # noqa: S608
            f"WHERE {self.builder.nearby_scope()} AND {where}"
        )

    # -- one filter ------------------------------------------------------------------

    def add(self, item: Row) -> None:
        if BaseQueryBuilder.is_datetime_filter(item):
            return
        column = _column_id(item)
        config = _filter_config(item)
        if not column or not isinstance(config, dict):
            raise UnsupportedFilterShapeError("filter key and config are required")
        kind = str(config.get("col_type") or config.get("colType") or "NORMAL").upper()
        filter_type = str(
            config.get("filter_type") or config.get("filterType") or ""
        ).lower()
        op = normalize_filter_op(config.get("filter_op") or config.get("filterOp"))
        op = _SHORT_OPS.get(op or "equals", op or "equals")
        raw = config.get("filter_value", config.get("filterValue"))

        if item.get("_eval_task_trace_root") is True:
            self._add_internal(column, raw)
        elif kind == "SPAN_ATTRIBUTE":
            types = config.get("attribute_value_types", config.get("attributeValueTypes"))
            self.leaves.append(self._attribute(column, filter_type, op, raw, types))
        elif kind == "EVAL_METRIC":
            self._add_eval(column, op, raw)
        # Names of filters, whatever type a caller sends them with; as an
        # annotation they would be read as the id of a label.
        elif column in {"has_annotation", "my_annotations"}:
            self._add_annotation_flag(column, op, raw, config)
        elif column == "annotator":
            self._add_annotator("", op, raw)
        elif kind == "ANNOTATION":
            self._add_annotation(column, filter_type, op, raw)
        elif column == "has_eval":
            self._add_has_eval(op, raw)
        elif kind not in {"NORMAL", "SYSTEM_METRIC", "TRACE_END_USER"}:
            raise UnsupportedFilterShapeError(f"unsupported filter type {kind!r}")
        elif column in {"tag", "tags"}:
            self._add_tags(_TAG_OPS.get(op, op), raw)
        elif column in _USER_COLUMNS:
            self.leaves.append(self._user(_USER_COLUMNS[column], op, raw))
        else:
            self.leaves.append(self._metric(column, kind, filter_type, op, raw))

    def _scope(self, *, root: bool) -> str:
        return ("root" if root else "any") if self.trace_grain else "span"

    def _add_internal(self, column: str, raw: Any) -> None:
        if column == "observation_type":
            self.leaves.append(
                _Leaf(f"{_TYPE_SQL} = {self.bind(_text(raw))}", self._scope(root=True))
            )
        elif column == "simulator_call":
            test = simulator_call_sql(self.bind)
            self.leaves.append(
                _Leaf(test if raw else f"NOT {test}", self._scope(root=True))
            )
        elif column == "simulation_marked":
            from tracer.services.simulation_visibility import marked_row_sql

            self.members.append(
                self._in_traces(self._spans(marked_row_sql()), negate=not raw)
            )
        else:
            raise UnsupportedFilterShapeError(f"unknown internal filter {column!r}")

    def _metric(
        self, column: str, kind: str, filter_type: str, op: str, raw: Any
    ) -> _Leaf:
        from tracer.utils.input_output_search import (
            INPUT_OUTPUT_SEARCH_COLUMN,
            validate_input_output_search,
        )

        system = kind != "NORMAL"
        if column == INPUT_OUTPUT_SEARCH_COLUMN:
            try:
                needle = validate_input_output_search(filter_type, op, raw)
            except ValueError as exc:
                raise UnsupportedFilterShapeError(str(exc)) from exc
            tests = [
                _compare(_content_sql(side), "contains", needle, "text", self.bind)
                for side in ("input", "output")
            ]
            listed = [
                _indexed_text_sql(f"{side}_text", needle, "ILIKE", self.bind)
                for side in ("input", "output")
            ]
            return _Leaf(
                f"({' OR '.join(tests)})",
                self._scope(root=False),
                indexed=f"({' OR '.join(listed)})",
            )
        if system and column in {"input", "output"}:
            blank = f"ifNull({column}, '') IN ('', '\"\"')"
            if op in {"is_null", "is_not_null"}:
                test = blank if op == "is_null" else f"NOT {blank}"
            else:
                test = _compare(
                    _content_sql(column), op, raw, "text", self.bind, fold=False
                )
            indexed = ""
            if op == "contains" and (needle := _operands(op, raw, "text")[0]):
                indexed = _indexed_text_sql(f"{column}_text", needle, "LIKE", self.bind)
            return _Leaf(test, self._scope(root=False), indexed=indexed)
        if column in {"environment", "release"} and system:
            # The writers resolve both, so the stored value is the one shown.
            stored = f"ifNull({_attr(column)}, '')"
            unset = f"{stored} IN ('', 'default')" if column == "environment" else ""
            unset = unset or f"{stored} = ''"
            if op in {"is_null", "is_not_null"}:
                test = unset if op == "is_null" else f"NOT ({unset})"
            else:
                value = f"if({stored} = '', 'default', {stored})"
                value = value if column == "environment" else stored
                test = _compare(value, op, raw, "text", self.bind, fold=False)
            return _Leaf(test, self._scope(root=False))
        # On the call list the simulation call has a provider's payload or not.
        linked = column in _CALL_LINK_COLUMNS and isinstance(
            self.builder, VoiceViewListBuilder
        )
        if linked or column in VOICE_TEXT_METRICS or column in VOICE_NUMBER_METRICS:
            text = linked or column in VOICE_TEXT_METRICS
            self._require_type(filter_type, "text" if text else "number")
            value = (
                _CALL_LINK_SQL
                if linked
                else VOICE_TEXT_METRICS.get(column) or VOICE_NUMBER_METRICS[column]
            )
            call = f"{_TYPE_SQL} = 'conversation'"
            if not self.trace_grain:  # A trace list reads roots only.
                call += " AND parent_span_id IS NULL"
            test = self._nullable(value, op, raw, "text" if text else "number")
            return _Leaf(f"({call} AND {test})", self._scope(root=True))
        prompts = _prompt_metrics()
        if column in prompts:
            self._require_type(filter_type, "text")
            absent = self.trace_grain and op == "is_null"
            test = self._nullable(
                prompts[column], "is_not_null" if absent else op, raw, "text"
            )
            return _Leaf(test, self._scope(root=False), absent=absent)
        if system and column in _ANY_SPAN_VOICE_NUMBERS:
            self._require_type(filter_type, "number")
            value = _ANY_SPAN_VOICE_NUMBERS[column]
            return _Leaf(
                self._nullable(value, op, raw, "number"), self._scope(root=False)
            )
        if column in _SPAN_COLUMNS:
            return self._column(column, filter_type, op, raw)
        if system:
            # An unknown metric is an attribute the sender named.
            return self._attribute(column, filter_type, op, raw, None)
        raise UnsupportedFilterShapeError(f"unsupported filter {column!r}")

    @staticmethod
    def _require_type(filter_type: str, kind: str) -> None:
        allowed = _TEXT_TYPES if kind == "text" else {"number"}
        if filter_type not in allowed:
            raise UnsupportedFilterShapeError(f"this metric requires a {kind} filter")

    def _nullable(self, value: str, op: str, raw: Any, kind: str) -> str:
        if op == "is_null":
            return f"({value}) IS NULL"
        if op == "is_not_null":
            return f"({value}) IS NOT NULL"
        return _compare(f"({value})", op, raw, kind, self.bind)

    def _column(self, column: str, filter_type: str, op: str, raw: Any) -> _Leaf:
        value, kind = _SPAN_COLUMNS[column]
        root = column not in _ANY_SPAN_COLUMNS
        usage = _USAGE_OF_EXPRESSION.get(value)
        if usage and self.builder.USAGE_TOTALS:
            self._require_type(filter_type, "number")
            self.members.append(self._usage_total(usage, op, raw))
            return _Leaf("1 = 1", self._scope(root=True))
        if kind == "number":
            self._require_type(filter_type, "number")
        if op in {"is_null", "is_not_null"}:
            blank = f"{value} IS NULL"
            if kind == "text":
                blank = f"ifNull({value}, '') IN ('', '{NIL_UUID}')"
            test = blank if op == "is_null" else f"NOT ({blank})"
            if usage == "cost":
                test = _UNPRICED_SQL if op == "is_null" else _PRICED_SQL
            return _Leaf(test, self._scope(root=root))
        # A trace's own id lists can be long, and their ids have no case.
        fold = column not in {"trace_id", "span_id", "id", "project_id"}
        test = _compare(value, op, raw, kind, self.bind, fold=fold)
        if usage == "cost":
            test = f"({test} AND {_PRICED_SQL})"
        elif usage == "total_tokens":
            reported = _compare(_REPORTED_TOTAL_SQL, op, raw, kind, self.bind)
            test = (
                f"(({test} AND {_STORED_TOTAL_SQL}) "
                f"OR (total_tokens = 0 AND {_REPORTED_TOTAL_SQL} > 0 "
                f"AND {_COUNTED_SQL} AND {reported}))"
            )
        return _Leaf(test, self._scope(root=root))

    def _usage_total(self, usage: str, op: str, raw: Any) -> str:
        """The traces whose shown total matches."""
        # Under the names of ``_trace_columns``: ``_kept_rows`` reads the set by
        # them, and the server answers NULL, not an error, for one it lacks.
        names = [name.strip() for name in self._trace_columns.split(",")]
        columns = ", ".join(f"u_{name} AS {name}" for name in names)
        relation = self.builder.usage_sql(usage)
        if op in {"is_null", "is_not_null"}:
            test = f"total IS {'NOT ' if op == 'is_not_null' else ''}NULL"
        else:
            test = _compare("total", op, raw, "number", self.bind)
        return self._in_traces(f"SELECT {columns} FROM ({relation}) AS used WHERE {test}")  # noqa: S608

    # -- attributes --------------------------------------------------------------------

    def _attribute(
        self, key: str, filter_type: str, op: str, raw: Any, types: Any
    ) -> _Leaf:
        from tracer.utils.skill_files_read import (
            RESERVED_KEY_MESSAGE,
            reserved_value_key,
        )

        if reserved_value_key(key):
            raise UnsupportedFilterShapeError(RESERVED_KEY_MESSAGE)
        scope = self._scope(root=False)
        name = self.bind(key)
        stored = f"attributes[{name}]"
        # "Has no such attribute" is of the whole trace, not of one span of it.
        absent = self.trace_grain and op == "is_null"
        if filter_type in {"array", "map"}:
            found = "Array" if filter_type == "array" else "Object"
            held = f"JSONType(attributes_extra, {name}) = '{found}'"
            if op in {"is_null", "is_not_null"}:
                negate = op == "is_null" and not absent
                return _Leaf(f"NOT ({held})" if negate else held, scope, absent=absent)
            test = (
                self._array(name, op, raw)
                if filter_type == "array"
                else self._map(name, op, raw)
            )
            return _Leaf(f"({held} AND {test})", scope)
        if op in {"is_null", "is_not_null"}:
            missing = op == "is_null" and not absent
            return _Leaf(
                f"{stored} IS {'' if missing else 'NOT '}NULL", scope, absent=absent
            )
        if types is not None:
            return self._mixed(stored, filter_type, op, raw, types, scope)
        kind = "text" if filter_type in {"text", "string"} else filter_type
        if kind not in _STORED_TYPES:
            raise UnsupportedFilterShapeError("unsupported attribute type")
        return self._typed(stored, kind, op, raw, scope)

    def _typed(self, stored: str, kind: str, op: str, raw: Any, scope: str) -> _Leaf:
        """A comparison with an attribute of one type. The first test may let a
        value of another type through; the second does not."""
        values = _operands(op, raw, kind)
        cheap = f"{stored} IS NOT NULL"
        if op not in _NEGATIVE_OPS:
            cheap = _compare(stored, op, raw, kind, self.bind)
            if kind == "text" and not any(map(_in_a_scalar, values)):
                # No number and no yes or no reads like this text.
                return _Leaf(cheap, scope)

        alias = self._alias()
        typed = f"toTypeName({alias}) IN {_STORED_TYPES[kind]}"
        exact = f"({typed} AND {_compare(alias, op, raw, kind, self.bind)})"
        return _Leaf(cheap, scope, value=stored, alias=alias, exact=exact)

    def _alias(self) -> str:
        return f"held_{len(self.leaves)}"

    def _mixed(
        self, stored: str, filter_type: str, op: str, raw: Any, types: Any, scope: str
    ) -> _Leaf:
        """An ``in`` list whose picked values are of several types."""
        if op not in {"in", "not_in"}:
            raise UnsupportedFilterShapeError(
                "attribute_value_types is only supported for in/not_in filters"
            )
        if not isinstance(raw, list) or not isinstance(types, list) or not raw:
            raise UnsupportedFilterShapeError("attribute_value_types must be a list")
        if len(raw) != len(types):
            raise UnsupportedFilterShapeError(
                "attribute_value_types must align one-for-one with filter_value"
            )
        by_kind: dict[str, list[Any]] = {}
        for value, named in zip(raw, types, strict=True):
            kind = {"string": "text"}.get(named or filter_type, named or filter_type)
            if kind not in _STORED_TYPES:
                raise UnsupportedFilterShapeError("unsupported attribute type")
            by_kind.setdefault(kind, []).append(value)
        for kind, values in by_kind.items():
            _operands("in", values, kind)

        alias = self._alias()
        typed, matched = [], []
        for kind, values in by_kind.items():
            of_kind = f"toTypeName({alias}) IN {_STORED_TYPES[kind]}"
            typed.append(of_kind)
            same = _compare(alias, "in", values, kind, self.bind)
            matched.append(f"({of_kind} AND {same})")
        exact = f"({' OR '.join(matched)})"
        if op == "not_in":
            exact = f"(({' OR '.join(typed)}) AND NOT {exact})"
        return _Leaf(
            f"{stored} IS NOT NULL", scope, value=stored, alias=alias, exact=exact
        )

    def _array(self, name: str, op: str, raw: Any) -> str:
        from tracer.utils.filter_operators import JSON_ARRAY_FILTER_MAX_MEMBERS

        if op not in {"contains", "not_contains"} or not isinstance(raw, list) or not raw:
            raise UnsupportedFilterShapeError("an array filter needs contains and values")
        if len(raw) > JSON_ARRAY_FILTER_MAX_MEMBERS:
            raise UnsupportedFilterShapeError("too many array filter values")
        tests = " OR ".join(_json_scalar_equals("item", one, self.bind) for one in raw)
        found = f"arrayExists(item -> ({tests}), JSONExtractArrayRaw(attributes_extra, {name}))"
        return found if op == "contains" else f"NOT {found}"

    def _map(self, name: str, op: str, raw: Any) -> str:
        from tracer.utils.filter_operators import validate_json_map_filter_value

        if op not in {"equals", "not_equals", "contains", "not_contains"}:
            raise UnsupportedFilterShapeError(f"unsupported JSON map operation {op!r}")
        try:
            members = validate_json_map_filter_value(raw)
        except ValueError as exc:
            raise UnsupportedFilterShapeError(str(exc)) from exc
        tests = [
            _json_scalar_equals(
                f"JSONExtractRaw(attributes_extra, {name}, {self.bind(key)})",
                value,
                self.bind,
            )
            for key, value in members.items()
        ]
        if op in {"equals", "not_equals"}:
            whole = f"JSONExtractRaw(attributes_extra, {name})"
            tests.append(f"JSONLength({whole}) = {len(members)}")
        matched = f"({' AND '.join(tests)})"
        return f"NOT {matched}" if op in _NEGATIVE_OPS else matched

    # -- users and tags ----------------------------------------------------------------

    def _user(self, column: str, op: str, raw: Any) -> _Leaf:
        """Of an end user. A merged user's spans hold its old ids too."""
        scope = self._scope(root=False)
        held = f"ifNull(end_user_id, '') NOT IN ('', '{NIL_UUID}')"
        if op in {"is_null", "is_not_null"} and column != "user_id_hash":
            if op == "is_not_null":
                return _Leaf(held, scope)
            if self.trace_grain:
                return _Leaf(held, scope, absent=True)
            return _Leaf(f"NOT ({held})", scope)
        negative = op in _NEGATIVE_OPS or op == "is_null"
        positive = {
            "not_equals": "equals",
            "not_in": "in",
            "not_contains": "contains",
            "is_null": "is_not_null",
        }.get(op, op)
        if positive == "is_not_null":
            test = f"ifNull({column}, '') != ''"
        else:
            test = _compare(column, positive, raw, "text", self.bind, fold=False)
        users = (
            "SELECT end_user_id FROM curated_end_users "  # noqa: S608
            f"WHERE {self.builder.project_predicate()} AND is_deleted = 0 AND {test}"
        )
        # A merged user is one row, under any id of its group, and spans hold them
        # all: from the ids that match to their groups, and to every id of those.
        groups = (
            f"SELECT new_id FROM end_user_id_remap WHERE old_id IN ({users}) "  # noqa: S608
            f"UNION ALL SELECT new_id FROM end_user_id_remap WHERE new_id IN ({users})"
        )
        merged = f"new_id IN (SELECT new_id FROM ({groups}) AS touched)"  # noqa: S608
        ids = (
            f"SELECT end_user_id AS user_key FROM ({users}) AS named UNION ALL "  # noqa: S608
            f"SELECT old_id AS user_key FROM end_user_id_remap WHERE {merged} UNION ALL "
            f"SELECT new_id AS user_key FROM end_user_id_remap WHERE {merged}"
        )
        matched = f"end_user_id IN (SELECT user_key FROM ({ids}) AS keys)"  # noqa: S608
        if negative:
            matched = f"{held} AND NOT ({matched})"
        return _Leaf(f"({matched})", scope)

    def _add_tags(self, op: str, raw: Any) -> None:
        """The tags a trace shows: those saved in the app when there are any
        saved, an empty list included, else the ingested ones."""
        project = self.builder.project_predicate()
        columns = self._trace_columns
        saved = (
            f"SELECT {columns.replace('trace_id', 'entity_id')} FROM saved_tags "  # noqa: S608
            f"WHERE {project} AND entity_type = 'trace' AND is_deleted = 0"
        )
        if op in {"is_null", "is_not_null"}:

            def test(tags: str) -> str:
                return f"length(JSONExtractArrayRaw({tags})) > 0"

        elif op in {"contains", "not_contains"}:
            values = raw if isinstance(raw, list) else [raw]

            def test(tags: str) -> str:
                exact = _tag_match(tags, values, self.bind)
                if len(values) > _MAX_PATTERNS:
                    return exact
                named = _tag_names_sql(tags, values, self.bind)
                return f"{named} AND {exact}" if named else exact

        else:
            raise UnsupportedFilterShapeError(f"unsupported tag operation {op!r}")
        shown = (
            f"SELECT {columns} FROM curated_traces "  # noqa: S608
            f"WHERE {project} AND is_deleted = 0 AND {test('tags')} "
            f"AND {self._trace_key} NOT IN ({saved}) "
            f"UNION ALL {saved.replace('entity_id FROM', 'entity_id AS trace_id FROM')} "
            f"AND {test('tags')}"
        )
        self.members.append(
            self._in_traces(
                f"SELECT {columns} FROM ({shown}) AS tagged",  # noqa: S608
                negate=op in {"is_null", "not_contains"},
            )
        )

    # -- evals -------------------------------------------------------------------------

    def _evals(self, config_ids: Sequence[str], where: str, *, negate: bool) -> str:
        """The listed rows with an eval of these configs. Trace ids of the eval
        table have no project, so an organization's list checks the spans too."""
        params = self.bind.many(config_ids)
        source = (
            f"SELECT trace_id, observation_span_id FROM {EVAL_TABLE} "  # noqa: S608
            f"WHERE {EVAL_LIVE_PREDICATE} AND custom_eval_config_id IN {params} "
            f"AND ifNull(trace_id, '') NOT IN ('', '{NIL_UUID}') {where}"
        )
        return self._eval_members(source, negate=negate)

    def _eval_members(self, source: str, *, negate: bool) -> str:
        word = "NOT IN" if negate else "IN"
        if not self.trace_grain:
            return (
                f"(trace_id, span_id) {word} (SELECT trace_id, observation_span_id "  # noqa: S608
                f"FROM ({source}) AS judged WHERE ifNull(observation_span_id, '') != '')"
            )
        relation = f"SELECT trace_id FROM ({source}) AS judged"  # noqa: S608
        return _TraceSet.of("trace_id", relation, negate=negate)

    def _add_eval(self, eval_id: str, op: str, raw: Any) -> None:
        known = self.builder.eval_filter_metadata
        if known is None:
            metadata = resolve_eval_filter_metadata(eval_id, self.builder.scope_projects)
        else:
            metadata = known.get(str(eval_id), EvalFilterMetadata((), "SCORE"))
        if not metadata.config_ids:
            self.members.append("0 = 1")
            return
        test, absent = _eval_value_sql(metadata.output_type, op, raw, self.bind)
        # Each span counts by its newest completed result, as its cell does.
        newest = (
            "SELECT trace_id, observation_span_id, output_bool, output_float, "  # noqa: S608
            "output_str, output_str_list, row_number() OVER (PARTITION BY trace_id, "
            "custom_eval_config_id, observation_span_id "
            f"ORDER BY {_eval_time_sql('created_at')} DESC, id DESC) AS newest "
            f"FROM {EVAL_TABLE} WHERE {EVAL_LIVE_PREDICATE} AND {_COMPLETED_SQL} "
            f"AND custom_eval_config_id IN {self.bind.many(metadata.config_ids)} "
            f"AND ifNull(trace_id, '') NOT IN ('', '{NIL_UUID}')"
        )
        source = (
            f"SELECT trace_id, observation_span_id FROM ({newest}) AS ranked "  # noqa: S608
            f"WHERE newest = 1 AND {test}"
        )
        self.members.append(self._eval_members(source, negate=absent))

    def _add_has_eval(self, op: str, raw: Any) -> None:
        wanted = _meta_flag("has_eval", op, raw) if op != "is_null" else False
        if op == "is_null":
            self.members.append("0 = 1")
        elif wanted is not None:
            configs = self.builder.eval_config_ids
            if configs:
                self.members.append(self._evals(configs, "", negate=not wanted))
            elif wanted:
                self.members.append("0 = 1")

    # -- annotations -------------------------------------------------------------------

    def _scored(self, where: str, *, project: str | None = None) -> str:
        """``(columns of the listed row, label_id)`` of the live scores that
        match, of the request's projects or of this one."""
        stamped = self._stamped(where, project)
        if self.builder.unstamped_scores is None:
            return stamped
        return f"{stamped} UNION ALL {self._unstamped(where, project)}"

    def _unstamped(self, where: str, project: str | None) -> str:
        """The scores older than the project stamp, which name no project. Each
        belongs to the project that holds its span or trace, and only when one
        project of the score's own organization does: ids are chosen by senders,
        so with two holders nothing says whose the score is, and it is left out.
        """
        scope = self.builder.unstamped_scores
        assert scope is not None
        organization = self.bind(scope.organization_id)
        projects = f"project_id IN {self.bind.many(scope.project_ids)}"

        def scores(columns: str, held: str) -> str:
            return (
                f"SELECT {columns} FROM {ANNOTATION_TABLE} "  # noqa: S608
                "WHERE ifNull(tracer_project_id, '') = '' "
                f"AND organization_id = {organization} "
                f"AND NOT ifNull(deleted, false) AND {held} AND ({where})"
            )

        def owned(key: str, column: str, held: str, joined: str = "") -> str:
            given = scores(f"id AS score_id, label_id, trace_id AS of_trace, {column}", held)
            ids = scores(column, held)
            # Without such a score, which is the rule, no span is read.
            some = f"(SELECT if(count() = 0, {_NEVER_NS}, 0) FROM ({ids}) AS asked)"
            holders = (
                "SELECT project_id AS h_project, trace_id AS h_trace, "  # noqa: S608
                f"{key} AS h_key FROM spans WHERE {projects} AND is_deleted = 0 "
                f"AND start_ns >= {some} AND {key} IN ({ids}) "
                "GROUP BY h_project, h_trace, h_key"
            )
            return (
                "SELECT any(h.h_project) AS project_id, "  # noqa: S608
                "groupUniqArray(h.h_trace) AS traces, any(h.h_key) AS entity, "
                f"any(s.label_id) AS label_id FROM ({given}) AS s "
                f"INNER JOIN ({holders}) AS h ON h.h_key = s.{column} {joined}"
                "GROUP BY s.score_id HAVING uniqExact(h.h_project) = 1"
            )

        by_span = owned(
            "span_id",
            "observation_span_id",
            "ifNull(observation_span_id, '') != ''"
            + (" AND ifNull(trace_id, '') = ''" if self.trace_grain else ""),
            "WHERE ifNull(s.of_trace, '') = '' OR s.of_trace = h.h_trace ",
        )
        own = (
            f"project_id = {self.bind(project)}"
            if project is not None
            else self.builder.project_predicate()
        )
        if not self.trace_grain:
            return (
                "SELECT project_id, arrayJoin(traces) AS trace_id, "  # noqa: S608
                f"entity AS span_id, label_id FROM ({by_span}) AS unstamped WHERE {own}"
            )
        by_trace = owned("trace_id", "trace_id", "ifNull(trace_id, '') != ''")
        return " UNION ALL ".join(
            "SELECT project_id, arrayJoin(traces) AS trace_id, label_id "  # noqa: S608
            f"FROM ({relation}) AS unstamped WHERE {own}"
            for relation in (by_span, by_trace)
        )

    def _stamped(self, where: str, project: str | None) -> str:
        """The scores that name their project. One names its trace, or only its
        span."""
        projects = self.builder.project_predicate().replace("project_id ", "tracer_project_id ", 1)
        if project is not None:
            projects = f"tracer_project_id = {self.bind(project)}"
        live = f"{projects} AND NOT ifNull(deleted, false) AND {where}"
        if not self.trace_grain:
            # Two traces can hold the same span id. A score that names its trace
            # is of that one; one that does not is of every holder.
            of_span = (
                f"FROM {ANNOTATION_TABLE} WHERE {live} "
                "AND ifNull(observation_span_id, '') != '' "
                "AND ifNull(trace_id, '')"
            )
            bare = f"{of_span} IN ('', '{NIL_UUID}')"
            ids = f"SELECT observation_span_id {bare}"  # noqa: S608
            # Without a score that names no trace no span is read.
            some = f"(SELECT if(count() = 0, {_NEVER_NS}, 0) FROM ({ids}) AS asked)"
            return (
                "SELECT tracer_project_id AS project_id, trace_id AS trace_id, "  # noqa: S608
                "observation_span_id AS span_id, label_id "
                f"{of_span} NOT IN ('', '{NIL_UUID}') "
                "UNION ALL SELECT held.project_id AS project_id, "
                "held.trace_id AS trace_id, held.span_id AS span_id, "
                "scored.label_id AS label_id FROM (SELECT tracer_project_id, "
                f"observation_span_id, label_id {bare}) AS scored "
                "INNER JOIN (SELECT project_id, trace_id, span_id FROM spans "
                f"WHERE {self.builder.project_where()} AND start_ns >= {some} "
                f"AND span_id IN ({ids})) AS held "
                "ON held.span_id = scored.observation_span_id "
                "AND held.project_id = scored.tracer_project_id"
            )
        return (
            "SELECT tracer_project_id AS project_id, trace_id AS trace_id, label_id "  # noqa: S608
            f"FROM {ANNOTATION_TABLE} WHERE {live} AND ifNull(trace_id, '') != '' "
            "UNION ALL SELECT held.project_id AS project_id, held.trace_id AS trace_id, "
            "scored.label_id AS label_id FROM (SELECT tracer_project_id, "
            f"observation_span_id, label_id FROM {ANNOTATION_TABLE} WHERE {live} "
            "AND ifNull(trace_id, '') = '' AND ifNull(observation_span_id, '') != '') "
            "AS scored INNER JOIN (SELECT project_id, trace_id, span_id FROM spans "
            f"WHERE {self.builder.project_where()}) AS held "
            "ON held.span_id = scored.observation_span_id "
            "AND held.project_id = scored.tracer_project_id"
        )

    def _score_members(self, where: str, *, negate: bool = False) -> str:
        source = self._scored(where)
        word = "NOT IN" if negate else "IN"
        if self.trace_grain:
            return self._in_traces(
                f"SELECT {self._trace_columns} FROM ({source}) AS scores",  # noqa: S608
                negate=negate,
            )
        return (
            f"({_SPAN_IDENTITY}) {word} "
            f"(SELECT {_SPAN_IDENTITY} FROM ({source}) AS scores)"  # noqa: S608
        )

    def _add_annotation(self, column: str, filter_type: str, op: str, raw: Any) -> None:
        label_id, _, _ = column.partition("**")
        label = f"label_id = {self.bind(label_id)}"
        if op in {"is_null", "is_not_null"}:
            self.members.append(self._score_members(label, negate=op == "is_null"))
        elif filter_type == "annotator":
            self._add_annotator(f"{label} AND ", op, raw)
        else:
            test = _score_value_sql(filter_type, op, raw, self.bind)
            self.members.append(self._score_members(f"{label} AND {test}"))

    def _add_annotator(self, label: str, op: str, raw: Any) -> None:
        somebody = f"{label}ifNull(annotator_id, '') != ''"
        if op in {"is_null", "is_not_null"}:
            anybody = somebody if op == "is_not_null" else f"{label}1 = 1"
            self.members.append(self._score_members(anybody, negate=op == "is_null"))
            return
        people = _asked_annotators(raw)
        given = f"{label}annotator_id IN {self.bind.many(people)}"
        if op in _NEGATIVE_OPS:
            self.members.append(self._score_members(f"{label}1 = 1"))
        self.members.append(self._score_members(given, negate=op in _NEGATIVE_OPS))

    def _add_annotation_flag(self, column: str, op: str, raw: Any, config: Row) -> None:
        if op == "is_null":
            self.members.append("0 = 1")
            return
        wanted = _meta_flag(column, op, raw)
        if wanted is None:
            return
        if column == "my_annotations":
            person = config.get("user_id") or config.get("userId")
            if not person:
                # The caller is bound by the server. Without one the filter
                # selects nothing; it never shows another person's rows.
                self.members.append("0 = 1")
                return
            mine = f"annotator_id = {self.bind(str(person))}"
            self.members.append(self._score_members(mine, negate=not wanted))
            return
        self._add_completeness(wanted)

    def _add_completeness(self, wanted: bool) -> None:
        """"Annotated" is a score for every label of the row's own project."""
        by_project = self.builder.annotation_label_ids_by_project
        if by_project is None:
            by_project = dict.fromkeys(self.builder.scope_projects, self.builder.annotation_label_ids)
        complete = []
        for project, labels in by_project.items():
            labels = _ids(labels)
            if not labels:
                continue
            source = self._scored(
                f"label_id IN {self.bind.many(labels)}", project=str(project)
            )
            entity = self._trace_columns if self.trace_grain else _SPAN_IDENTITY
            complete.append(
                f"SELECT {entity} FROM ({source}) AS scores GROUP BY {entity} "  # noqa: S608
                f"HAVING uniqExact(label_id) >= {len(labels)}"
            )
        if not complete:
            self.members.append("0 = 1" if wanted else "1 = 1")
            return
        entity = self._trace_columns if self.trace_grain else _SPAN_IDENTITY
        union = " UNION ALL ".join(complete)
        relation = f"SELECT {entity} FROM ({union}) AS annotated"  # noqa: S608
        if self.trace_grain:
            self.members.append(self._in_traces(relation, negate=not wanted))
        else:
            word = "IN" if wanted else "NOT IN"
            self.members.append(f"({_SPAN_IDENTITY}) {word} ({relation})")

    # -- skills ------------------------------------------------------------------------

    def add_skills(self, filters: Sequence[Row]) -> None:
        """The SKILL groups of the request, together: a group is of one load."""
        items = [item for item in filters if is_skill_filter(item)]
        if not items:
            return
        if self.builder.project_ids or not self.trace_grain:
            raise UnsupportedFilterShapeError("SKILL filters need one project's traces")
        window = SkillEvidenceWindow.from_bounds(
            self.builder.start_date, self.builder.end_date, filters
        )
        project = str(self.builder.project_id)
        selected = SkillTraceFilter(
            project, items, window, verified_skill_identities(project)
        )
        self.builder.params.update(selected.params)
        ctes = f"WITH {', '.join(selected.ctes)} " if selected.ctes else ""
        self.members.append(self._in_traces(f"{ctes}{selected.traces_sql()}"))
        if len(selected.root_statuses) > 1:
            self.members.append("0 = 1")  # one root cannot be both
        elif selected.root_statuses:
            sign = "=" if "error" in selected.root_statuses else "!="
            self.leaves.append(_Leaf(f"status {sign} 'ERROR'", "root"))


def verified_skill_identities(project_id: str) -> list[tuple[str, str, str]]:
    """``(skill, version, digest)`` of every version the project's workspace
    published. A load that names another identity is not evidence of a skill."""
    from model_hub.selectors.skills_hub_v12 import cohort_skill_versions
    from tracer.models.project import Project

    project = (
        Project.no_workspace_objects.filter(id=project_id, deleted=False)
        .values("organization_id", "workspace_id")
        .first()
    )
    if not project or not project["workspace_id"]:
        return []
    versions = cohort_skill_versions(
        organization_id=project["organization_id"],
        workspace_ids=[project["workspace_id"]],
    ).values_list("skill_id", "id", "digest")[:10_001]
    found = [(str(skill), str(version), digest) for skill, version, digest in versions]
    if len(found) > 10_000:
        raise ResultLimitExceeded("too many skill versions")
    return found


def _content_sql(column: str) -> str:
    """Input or output as the lists show it: a JSON string without its quotes."""
    quoted = (
        f"startsWith({column}, '\"') AND endsWith({column}, '\"') "
        f"AND JSONType({column}) = 'String'"
    )
    return f"if({quoted}, {_json_item_text(column)}, {column})"


# -- list builders -----------------------------------------------------------------------


class PageIdentity(NamedTuple):
    """The span a list row stands for: a trace's root, or the span itself."""

    project_id: str
    trace_id: str
    span_id: str
    start_ns: int

    @property
    def start_us(self) -> int:
        return self.start_ns // _MICROSECOND


@dataclass(frozen=True)
class _Parts:
    """The filters of a list, by what they read."""

    # Of the listed span itself.
    of_row: list[str]
    # Of the listed span, tested again on what ``of_row`` leaves.
    again: list[_Leaf]
    # Of the trace of the listed span: whether it is in a set of traces.
    members: list[str]
    # ``members`` without the slow test of an attribute's type: these can only
    # let more traces through.
    loose: list[str]
    # The members with that test, over the spans that meet one more predicate.
    near: Callable[[str], list[str]]
    # What finds the texts of the listed span (``_text_arms``).
    arms: list[str]


def _all(parts: Iterable[str]) -> str:
    return " AND ".join(f"({part})" for part in parts)


_MAX_I64_NS = (1 << 63) - 1
_SAFE_ID_SCOPE_RE = re.compile(
    r"^(?:trace_id|span_id)\s+(?:=\s*\{[a-zA-Z0-9_]+:String\}|IN\s*\{[a-zA-Z0-9_]+:Array\(String\)\})$"
)
# Native core numeric/time root columns accelerated by TrajectDB's Top-K
# ``try_vectorized_span_scan`` (SortCol::DurationNs / StartNs / CostUsd / Tokens).
_TOPK_ROOT_SORTS: dict[str, str] = {
    "latency": "duration_ms",
    "latency_ms": "duration_ms",
    "created_at": "start_ns",
    "start_time": "start_ns",
}
_TOPK_NON_USAGE_ROOT_SORTS: dict[str, str] = {
    "cost": "cost_usd",
    "prompt_tokens": "input_tokens",
    "completion_tokens": "output_tokens",
}
# Usage total columns where raw ``sum(col)`` is a sound upper bound for
# non-negative spans (``total_tokens`` can add reported tokens so it stays on
# the full path).
_TOPK_USAGE_DESC_SORTS: dict[str, str] = {
    "cost": "cost_usd",
    "prompt_tokens": "input_tokens",
    "completion_tokens": "output_tokens",
}


def _strip_outer_parens(expr: str) -> str:
    text = expr.strip()
    while text.startswith("(") and text.endswith(")"):
        depth, in_quote, escaped, wraps = 0, False, False, True
        for idx, ch in enumerate(text):
            if in_quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == "'":
                    in_quote = False
                continue
            if ch == "'":
                in_quote = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(text) - 1:
                    wraps = False
                    break
        if not wraps or depth != 0:
            break
        text = text[1:-1].strip()
    return text


def _top_level_conjuncts(expr: str) -> list[str]:
    """Split an SQL predicate on top-level ``AND`` (outside parens/quotes)."""
    text = _strip_outer_parens(expr)
    if not text:
        return []
    parts: list[str] = []
    depth, in_quote, escaped, start = 0, False, False, 0
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == "'":
                in_quote = False
            i += 1
            continue
        if ch == "'":
            in_quote = True
            i += 1
        elif ch == "(":
            depth += 1
            i += 1
        elif ch == ")":
            depth = max(0, depth - 1)
            i += 1
        elif (
            depth == 0
            and text[i : i + 2].upper() == "OR"
            and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_"))
            and (i + 2 == n or not (text[i + 2].isalnum() or text[i + 2] == "_"))
        ):
            return [text]
        elif (
            depth == 0
            and text[i : i + 3].upper() == "AND"
            and (i == 0 or text[i - 1].isspace() or text[i - 1] == ")")
            and (i + 3 == n or text[i + 3].isspace() or text[i + 3] == "(")
        ):
            parts.extend(_top_level_conjuncts(text[start:i]))
            i += 3
            start = i
        else:
            i += 1
    tail = _strip_outer_parens(text[start:])
    if tail:
        parts.append(tail)
    return parts


def _narrow_root_scope(base_scope: str, tests: Iterable[str]) -> str:
    """Narrow ``root_arms`` scope with safe bound ``trace_id`` / ``span_id``
    equality or ``IN`` conjuncts from ``tests`` so point lookups never scan
    the full time window checking for legacy unmarked roots."""
    extras: list[str] = []
    seen: set[str] = set()
    for test in tests:
        for conj in _top_level_conjuncts(test):
            if _SAFE_ID_SCOPE_RE.match(conj) and conj not in seen:
                seen.add(conj)
                extras.append(conj)
    return " AND ".join([base_scope, *extras]) if extras else base_scope


class _ViewListBuilder(BaseQueryBuilder):
    """One list request: its statement, and the fields of its rows."""

    GRAIN = "span"
    # Whether a filter on cost or tokens is of the trace's total.
    USAGE_TOTALS = False
    FIELDS: tuple[str, ...] = (
        "name",
        "observation_type",
        "service_name",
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
        "trace_name",
        "trace_session_id",
        "end_user_id",
        "created_at",
        "version_ns",
    )

    def __init__(
        self,
        project_id: str | None = None,
        project_ids: Sequence[str] | None = None,
        *,
        filters: list[Row] | None = None,
        eval_config_ids: Iterable[Any] | None = None,
        annotation_label_ids: Iterable[Any] | None = None,
        annotation_label_ids_by_project: Mapping[str, Iterable[Any]] | None = None,
        eval_filter_metadata: Mapping[str, EvalFilterMetadata] | None = None,
        project_version_id: str | None = None,
        search: str | None = None,
        simulation_filter: str = "include",
        unstamped_scores: UnstampedScores | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(project_id, project_ids, filters=filters, **kwargs)
        # Without it an annotation filter finds only scores that name a project.
        self.unstamped_scores = unstamped_scores
        self.eval_config_ids = _ids(eval_config_ids)
        self.annotation_label_ids = _ids(annotation_label_ids)
        self.annotation_label_ids_by_project = annotation_label_ids_by_project
        self.eval_filter_metadata = eval_filter_metadata
        self.project_version_id = str(project_version_id) if project_version_id else None
        self.search = search.strip() if search else None
        self.simulation_filter = simulation_filter
        self._compiled: tuple[str, list[_Leaf]] | None = None

    @property
    def scope_projects(self) -> list[str]:
        return list(self.project_ids or (str(self.project_id),))

    @staticmethod
    def parse_time_range(
        filters: list[Row], *, strict: bool = True
    ) -> tuple[datetime, datetime]:
        return BaseQueryBuilder.parse_time_range(filters, strict=strict)

    def requires_cursor_for_long_filtered_read(self) -> bool:
        """Whether this request must page with a cursor: a filter over more than
        an hour. The rule is the public one; clients rely on its 422."""
        filtered = any(not self.is_datetime_filter(item) for item in self.filters)
        long = self.end_date - self.start_date > timedelta(hours=1)
        return bool((filtered or self.search) and long)

    def supports_bounded_filter_scan(self) -> bool:
        return True

    def bounded_filter_degraded_error_code(self) -> str | None:
        return None

    # -- scopes ----------------------------------------------------------------------

    def nearby_scope(self) -> str:
        """The live spans that can belong to a trace of the window."""
        self.params["near_ns"] = to_ns(self.start_date - CHILD_START_FLOOR)
        try:
            upper = to_ns(self.end_date + CHILD_START_FLOOR)
        except OverflowError:
            upper = _MAX_I64_NS
        self.params["near_end_ns"] = min(upper, _MAX_I64_NS)
        return (
            f"{self.project_where()} AND start_ns >= {{near_ns:Int64}} "
            "AND start_ns < {near_end_ns:Int64}"
        )

    def usage_sql(self, usage: str) -> str:
        """``(u_project_id, u_trace_id, total)`` of the traces near the window,
        as their rows show it: without spans that repeat another's usage, and
        NULL for a cost with an unknown part."""
        column = _USAGE_SQL[usage]
        shown = f"u_{column}"
        if usage == "cost":
            shown = f"if(unpriced > 0, NULL, {shown})"
        used = trace_totals_sql(
            [column],
            self.nearby_scope(),
            single_project=len(self.scope_projects) == 1,
        )
        return (
            f"SELECT u_project_id, u_trace_id, {shown} AS total "  # noqa: S608
            f"FROM {used} AS used_by_trace"
        )

    # -- filters -----------------------------------------------------------------------

    def _extra_filters(self) -> list[Row]:
        return []

    def compiled(self) -> tuple[str, list[_Leaf]]:
        """``(predicate over spans, the filters to test again)``. A filter that
        cannot be stated raises ``UnsupportedFilterShapeError``."""
        if self._compiled is not None:
            return self._compiled
        compiler = ViewFilterCompiler(self)
        filters = [*self.filters, *self._extra_filters()]
        for item in filters:
            if not isinstance(item, dict):
                raise UnsupportedFilterShapeError("filter must be an object")
            if not is_skill_filter(item):
                try:
                    compiler.add(item)
                except UnsupportedFilterShapeError:
                    raise
                except (TypeError, ValueError, KeyError) as exc:
                    raise UnsupportedFilterShapeError(str(exc)) from exc
        compiler.add_skills(filters)
        if self.search:
            compiler.leaves.append(self._search(compiler.bind))
        # A text of the listed span itself. On a trace list one is of any span.
        texts = [leaf for leaf in compiler.leaves if leaf.indexed and leaf.scope != "any"]
        where = [
            leaf.where
            for leaf in compiler.leaves
            if leaf.scope != "any" and leaf not in texts
        ]
        again = [leaf for leaf in compiler.leaves if leaf.exact and leaf.scope != "any"]
        any_span = [leaf for leaf in compiler.leaves if leaf.scope == "any"]
        if self.project_version_id:
            version = compiler.bind(self.project_version_id)
            where.append(f"{_attr('project_version_id')} = {version}")
        for first, end in self.excluded_ranges():
            low, high = compiler.bind(first, "Int64"), compiler.bind(end, "Int64")
            where.append(f"(start_ns < {low} OR start_ns >= {high})")
        members = [part for part in compiler.members if part != "1 = 1"]

        def member(leaf: _Leaf, near: str = "") -> str:
            return self._any_span(compiler, leaf, near)

        self._parts = _Parts(
            of_row=[part for part in where if part != "1 = 1"],
            again=again,
            members=[*map(member, any_span), *members],
            # What lets more traces through and is quick to read.
            loose=[
                *(
                    member(leaf if leaf.absent else replace(leaf, exact=""))
                    for leaf in any_span
                ),
                *members,
            ],
            near=lambda near: [
                member(leaf, near)
                for leaf in any_span
                if leaf.exact and not leaf.absent
            ],
            arms=self._text_arms(texts),
        )
        every = [*self._parts.of_row, *self._parts.members]
        self._compiled = (
            _all([*every, *(leaf.where for leaf in texts)]),
            again,
        )
        return self._compiled

    def _text_arms(self, texts: Sequence[_Leaf]) -> list[str]:
        """What finds the spans that meet every one of ``texts``: predicates no
        two of which one span meets, and ``""`` when there is none to meet."""
        if not texts:
            return [""]
        return indexed_arms(
            self.nearby_scope(),
            [leaf.indexed for leaf in texts],
            [leaf.where for leaf in texts],
        )

    def row_arms(self) -> list[str]:
        """``compiled()[0]`` in as many predicates as its texts need, for a
        ``UNION ALL``: tested together they read every span whole."""
        self.compiled()
        every = [*self._parts.of_row, *self._parts.members]
        return [_all([*every, arm] if arm else every) for arm in self._parts.arms]

    def excluded_ranges(self) -> list[tuple[int, int]]:
        found = self.analyze_bounded_datetime_filters(self.filters, strict=True)
        return [(to_ns(first), to_ns(end)) for first, end in found.exclusions]

    def _any_span(
        self, compiler: ViewFilterCompiler, leaf: _Leaf, near: str = ""
    ) -> str:
        """The traces with a span that meets ``leaf``; ``near`` is one more test
        of those spans."""
        columns = compiler._trace_columns
        where = f"{leaf.where} AND {near}" if near else leaf.where
        relation = compiler._spans(where)
        if leaf.indexed:
            scope = self.nearby_scope()
            arms = [f"{scope} AND {arm}" for arm in self._text_arms([leaf])]
            relation = union_sql(columns, arms)
        if leaf.exact:
            inner = (
                f"SELECT {columns}, {leaf.value} AS {leaf.alias} FROM spans "  # noqa: S608
                f"WHERE {self.nearby_scope()} AND {where}"
            )
            relation = f"SELECT {columns} FROM ({inner}) AS near WHERE {leaf.exact}"  # noqa: S608
        return compiler._in_traces(relation, negate=leaf.absent)

    def _search(self, bind: _Bind) -> _Leaf:
        needle = str(self.search)
        tests = [
            _compare(column, "contains", needle, "text", bind)
            for column in ("name", _TRACE_NAME_SQL, "trace_id")
        ]
        return _Leaf(f"({' OR '.join(tests)})", "root")

    # -- the page statement --------------------------------------------------------------

    def _row_predicate(self) -> str:
        """One more test of the listed span."""
        return ""

    def rows_sql(
        self,
        columns: str,
        where: Iterable[str],
        cut: str = "",
        *,
        root_scope: str | None = None,
    ) -> str:
        """``columns`` of the spans a row can stand for that meet ``where``: any
        span, or a root on a trace list. They start in ``[low_ns, high_ns)``. As
        ``union_sql`` does, ``cut`` is made in each of its reads."""
        tests = [part for part in (*where, self._row_predicate()) if part]
        if self.GRAIN != "trace":
            self.compiled()
            arms = [" AND ".join([*tests, arm] if arm else tests) for arm in self._parts.arms]
            return union_sql(columns, arms, cut)
        window = "start_ns >= {low_ns:Int64} AND start_ns < {high_ns:Int64}"
        base_scope = root_scope or f"{self.project_where()} AND {window}"
        arms = root_arms(_narrow_root_scope(base_scope, tests))
        return union_sql(columns, [" AND ".join([*tests, arm]) for arm in arms], cut)

    def build(self) -> tuple[str, Row]:
        """The first rows of the list, for a caller that needs no more."""
        return self.page_query(
            low_ns=to_ns(self.start_date),
            high_ns=to_ns(self.end_date),
            limit=self.page_size,
        )

    def page_query(
        self,
        *,
        low_ns: int,
        high_ns: int,
        limit: int,
        newest_first: bool = True,
        trace_id: str | None = None,
        span_id: str | None = None,
    ) -> tuple[str, Row]:
        """The identities of the matching rows that start in ``[low, high)``.

        Of the rows that start at the same time as the last of a full answer,
        some can be missing and any can be there: the reader of a page drops
        that whole instant and reads it again (``_whole_groups``). It saves the
        server from ordering every match by the ids too, 85 ms against 1 ms for
        20,000 roots.
        """
        word = "DESC" if newest_first else "ASC"
        keys = ", ".join(f"{name} {word}" for name in ("start_ns", *self.TOKEN_COLUMNS))
        cut = f"ORDER BY {keys} LIMIT {{row_limit:UInt64}}"
        self.compiled()
        if self._parts.members and newest_first and trace_id is None and span_id is None:
            if self.GRAIN == "trace":
                return self._newest_traces(low_ns, high_ns, limit, cut)
        one = trace_id is not None or span_id is not None
        quick = f"ORDER BY start_ns {word} LIMIT {{row_limit:UInt64}}"
        sql, params = self._matching(
            low_ns, high_ns, trace_id=trace_id, span_id=span_id, cut="" if one else quick
        )
        params["row_limit"] = limit
        return f"{sql} {cut}", params

    def _newest_traces(
        self, low_ns: int, high_ns: int, limit: int, cut: str
    ) -> tuple[str, Row]:
        """``page_query`` of a list that asks for something of a trace's other
        spans. The traces that have it are quick to find. Whether a span is a
        root is not: the server reads every span whole for it. So it is asked of
        the newest of those traces first.

        ``turn`` is a start from which twice a page of those traces begin. The
        roots from there on are the first rows of the list. When they fill the
        page nothing else is read. Otherwise (some of the traces have no root in
        the window, or an attribute of another type) the roots before ``turn``
        are read as well, so the page never ends early.
        """
        parts = self._parts
        names = "project_id, trace_id, span_id, start_ns"
        of_trace = "project_id, trace_id" if self.project_ids else "trace_id"
        # A set the trace must be in is tested on the narrow read of ``spans``;
        # one it must not be in, on the traces left: there it costs a join.
        inside = [m for m in parts.loose if isinstance(m, _TraceSet) and not m.negate]
        outside = [m for m in parts.loose if m not in inside]
        nearby = _all([self.nearby_scope(), "start_ns < {high_ns:Int64}", *inside])
        traces = (
            f"SELECT {of_trace}, min(start_ns) AS began, max(start_ns) AS ended "  # noqa: S608
            f"FROM spans WHERE {nearby} GROUP BY {of_trace}"
        )
        matched = _kept_rows(traces, f"{of_trace}, began, ended", outside)
        params = {
            **self.params,
            "low_ns": low_ns,
            "high_ns": high_ns,
            "row_limit": limit,
            "near_limit": 2 * limit,
        }
        row = _all(parts.of_row)

        def roots(
            first: str,
            end: str,
            more: str,
            members: Iterable[str],
            *,
            narrow_scope: str | None = None,
        ) -> str:
            window = f"start_ns >= {first} AND start_ns < {end}{more}"
            read = self.rows_sql(
                names,
                [self.project_where(), window, row],
                root_scope=narrow_scope,
            )
            return f"{_kept_rows(read, names, members)} {cut}"

        in_near = _TraceSet.of(of_trace, f"SELECT {of_trace} FROM near")  # noqa: S608
        in_matched = _TraceSet.of(of_trace, f"SELECT {of_trace} FROM matched")  # noqa: S608
        # Narrow root_arms scope to the near traces (single-project) and rest
        # sub-window so needle filters (e.g., span_id, tag) never check the
        # full time window for legacy unmarked roots.
        first_scope = (
            f"{self.project_where()} AND start_ns >= (SELECT turn FROM bound) "
            f"AND start_ns < {{high_ns:Int64}} AND {in_near}"
            if not self.project_ids
            else f"{self.project_where()} AND start_ns >= (SELECT turn FROM bound) "
            "AND start_ns < {high_ns:Int64}"
        )
        rest_scope = (
            f"{self.project_where()} AND start_ns >= {{low_ns:Int64}} "
            "AND start_ns < (SELECT until FROM rest)"
        )
        # The slow tests are not made when no rows are left to test.
        if_any = f"start_ns >= (SELECT if(until = {{low_ns:Int64}}, {_NEVER_NS}, 0) FROM rest)"
        sql = f"""
            WITH matched AS (
                {matched}
            ), newest AS (
                SELECT began FROM matched ORDER BY began DESC LIMIT {{near_limit:UInt64}}
            ), bound AS (
                SELECT count() >= {{near_limit:UInt64}} AS more,
                    if(count() = 0, {{high_ns:Int64}},
                        greatest({{low_ns:Int64}}, min(began))) AS turn
                FROM newest
            ), near AS (
                SELECT {of_trace} FROM matched WHERE ended >= (SELECT turn FROM bound)
            ), first_rows AS (
                {roots("(SELECT turn FROM bound)", "{high_ns:Int64}", f" AND {in_near}", parts.near(in_near), narrow_scope=first_scope)}
            ), filled AS (
                SELECT count() >= {{row_limit:UInt64}} AS whole FROM first_rows
            ), rest AS (
                SELECT if((SELECT whole FROM filled) OR NOT more,
                    {{low_ns:Int64}}, turn) AS until FROM bound
            ), other_rows AS (
                {roots("{low_ns:Int64}", "(SELECT until FROM rest)", "", [in_matched, *parts.near(if_any)], narrow_scope=rest_scope)}
            )
            SELECT {names} FROM (
                SELECT {names} FROM first_rows UNION ALL SELECT {names} FROM other_rows
            ) AS listed {cut}"""  # noqa: S608 - fragments built in code
        return sql, params

    def _matching(
        self,
        low_ns: int,
        high_ns: int,
        *,
        trace_id: str | None = None,
        span_id: str | None = None,
        columns: str = "project_id, trace_id, span_id, start_ns",
        computed: Sequence[tuple[str, str]] = (),
        cut: str = "",
    ) -> tuple[str, Row]:
        """``columns`` of every matching row, in no order, and ``computed``, each
        a name and its expression over ``spans``. With ``cut``, an order and a
        limit, each read of ``spans`` that needs no further test is cut by it."""
        _, again = self.compiled()
        members = self._parts.members if self.GRAIN == "trace" else []
        # The members of a trace list are tested on the roots found: next to
        # ``parent_span_id`` the server walks the whole set of traces again for
        # every span. The texts of a span list are in the arms of ``rows_sql``.
        predicate = _all([*self._parts.of_row, *([] if members else self._parts.members)])
        params = {**self.params, "low_ns": low_ns, "high_ns": high_ns}
        where = [
            self.project_where(),
            "start_ns >= {low_ns:Int64} AND start_ns < {high_ns:Int64}",
        ]
        for name, value in (("trace_id", trace_id), ("span_id", span_id)):
            if value is not None:
                params[f"only_{name}"] = str(value)
                where.append(f"{name} = {{only_{name}:String}}")
        where.append(predicate)
        listed = ", ".join([columns, *(name for name, _ in computed)])
        read = [
            *dict.fromkeys(
                [*columns.split(", "), *(["project_id", "trace_id"] if members else [])]
            ),
            *(f"{sql} AS {name}" for name, sql in computed),
            *(f"{leaf.value} AS {leaf.alias}" for leaf in again),
        ]
        if again or members:
            sql = self.rows_sql(", ".join(read), where)
            sql = _kept_rows(sql, listed, [*(leaf.exact for leaf in again), *members])
        else:
            sql = self.rows_sql(", ".join(read), where, cut)
            if self.GRAIN == "trace" or len(self._parts.arms) > 1:
                sql = f"SELECT {listed} FROM ({sql}) AS every_row"  # noqa: S608
        return sql, params

    # -- order ----------------------------------------------------------------------------

    TOKEN_COLUMNS: tuple[str, ...] = ("span_id", "trace_id", "project_id")

    def token(self, identity: PageIdentity) -> Any:
        """The place of a row among those that start in the same microsecond, as
        the cursor of this list carries it."""
        raise NotImplementedError

    def order_key(self, identity: PageIdentity) -> tuple[int, Any]:
        return identity.start_us, self.token(identity)

    # -- rows ------------------------------------------------------------------------------

    def hydrate(
        self, reader: TrajectDbSpanReader, identities: Sequence[PageIdentity]
    ) -> list[Row]:
        """The rows of ``identities``, in their order. One that is gone, or is
        not what the list shows, is left out."""
        raise NotImplementedError


class SpanViewListBuilder(_ViewListBuilder):
    """The span list."""

    GRAIN = "span"
    ROW_IDENTITY = ("project_id", "trace_id", "id")

    @staticmethod
    def bounded_filter_row_order_token(row: Mapping[str, Any]) -> tuple[str, ...]:
        """The five texts of a span cursor after its time. The first three name
        the span; the others are kept so cursors keep their shape."""
        return (
            str(row.get("id", "")),
            str(row.get("trace_id", "")),
            str(row.get("project_id", "")),
            str(row.get("observation_type") or ""),
            str(row.get("service_name") or ""),
        )

    def token(self, identity: PageIdentity) -> tuple[str, str, str]:
        return identity.span_id, identity.trace_id, identity.project_id

    def filters_only_time(self) -> bool:
        """Whether the list is a whole time range, which is fast to count."""
        return not self.search and all(map(self.is_datetime_filter, self.filters))

    def count_query(self) -> tuple[str, Row]:
        """The exact number of spans of the request."""
        sql, params = self._matching(
            to_ns(self.start_date), to_ns(self.end_date), columns="span_id"
        )
        return f"SELECT count() AS total FROM ({sql}) AS listed", params  # noqa: S608

    def hydrate(
        self, reader: TrajectDbSpanReader, identities: Sequence[PageIdentity]
    ) -> list[Row]:
        if not identities:
            return []
        scope = SpanReadScope.of(project_ids={i.project_id for i in identities})
        wanted = [
            {"project_id": i.project_id, "trace_id": i.trace_id, "id": i.span_id}
            for i in identities
        ]
        found = {
            (row["project_id"], row["trace_id"], row["id"]): row
            for row in reader.load(scope, wanted, [*self.FIELDS, "parent_span_id"])
        }
        rows = [found.get((i.project_id, i.trace_id, i.span_id)) for i in identities]
        return [self._row(row) for row in rows if row is not None]

    @staticmethod
    def _row(row: Row) -> Row:
        return {**row, "_version": row["version_ns"]}


class TraceViewListBuilder(_ViewListBuilder):
    """The trace list: one row for each trace, its earliest live root."""

    GRAIN = "trace"

    @property
    def TOKEN_COLUMNS(self) -> tuple[str, ...]:  # type: ignore[override]
        names = ("trace_id", "project_id") if self.project_ids else ("trace_id",)
        return (*names, "span_id")

    def token(self, identity: PageIdentity) -> Any:
        if self.project_ids:
            return identity.trace_id, identity.project_id
        return identity.trace_id

    def _extra_filters(self) -> list[Row]:
        return {
            "exclude": [TRACE_SIMULATION_EXCLUSION_FILTER],
            "only": [TRACE_SIMULATION_ONLY_FILTER],
        }.get(self.simulation_filter, [])

    def hydrate(
        self, reader: TrajectDbSpanReader, identities: Sequence[PageIdentity]
    ) -> list[Row]:
        roots: dict[tuple[str, str], Row] = {}
        for project in dict.fromkeys(i.project_id for i in identities):
            found = reader.first_roots(
                SpanReadScope.of(project_id=project),
                [i.trace_id for i in identities if i.project_id == project],
                self.FIELDS,
            )
            roots.update({(project, trace): row for trace, row in found.items()})
        rows = []
        for identity in dict.fromkeys(identities):
            row = roots.get((identity.project_id, identity.trace_id))
            # A later root of a trace is not the trace's row.
            if row is not None and row["id"] == identity.span_id:
                rows.append(self._row(row))
        return rows

    @staticmethod
    def _row(row: Row) -> Row:
        return {
            **{key: value for key, value in row.items() if key != "name"},
            "root_span_id": row["id"],
            "span_name": row["name"],
            "_root_version": row["version_ns"],
        }

    # -- lists sorted by usage or latency ------------------------------------------------

    def _latency_cohort(self, sort_params: Sequence[Mapping[str, Any]]) -> bool:
        """Whether the page is of the slowest traces a Runtime card counted. The
        card's window is that of the skill loads: a trace of it may have started
        earlier. A set that expired or had another window is refused."""
        token = latency_cohort_token(list(sort_params), self.filters)
        if token is None:
            return False
        window = (to_ns(self.start_date) // 1000, to_ns(self.end_date) // 1000)
        try:
            resolve_cohort(token, self.scope_projects, latency_window=window)
        except ValueError as exc:
            raise UnsupportedFilterShapeError(str(exc)) from exc
        return True

    def _sorted_roots(
        self,
        sort_params: Sequence[Mapping[str, Any]],
        columns: str,
        computed: Sequence[tuple[str, str]] = (),
    ) -> tuple[str, Row]:
        low = self.start_date
        if self._latency_cohort(sort_params):
            low -= CHILD_START_FLOOR
        return self._matching(
            to_ns(low), to_ns(self.end_date), columns=columns, computed=computed
        )

    def _simple_root_where(
        self, sort_params: Sequence[Mapping[str, Any]]
    ) -> tuple[str, str, Row] | None:
        """``(base_where, narrow_scope, params)`` when the trace list has no
        post-filter (``again``) or trace-membership joins (``members``), else
        ``None``."""
        _, again = self.compiled()
        if again or self._parts.members:
            return None
        low = self.start_date
        if self._latency_cohort(sort_params):
            low -= CHILD_START_FLOOR
        params = {
            **self.params,
            "low_ns": to_ns(low),
            "high_ns": to_ns(self.end_date),
        }
        window = "start_ns >= {low_ns:Int64} AND start_ns < {high_ns:Int64}"
        predicate = _all(self._parts.of_row)
        tests = [
            part
            for part in (
                self.project_where(),
                window,
                predicate,
                self._row_predicate(),
            )
            if part
        ]
        base_where = " AND ".join(tests)
        narrow_scope = _narrow_root_scope(f"{self.project_where()} AND {window}", tests)
        return base_where, narrow_scope, params

    def _topk_root_sorted_query(
        self,
        sort_params: Sequence[Mapping[str, Any]],
        sort_col: str,
        word: str,
    ) -> tuple[str, Row] | None:
        """Fast single-statement Top-K pushdown for single numeric/time root
        sorts (e.g., ``duration_ms DESC``). Uses TrajectDB's vectorized
        ``try_vectorized_span_scan`` Top-K heap and deduplicates only the top
        candidates, falling back automatically inside the same statement if
        multi-root demotions or massive ties leave fewer than ``offset + limit``
        traces strictly ahead of the candidate cutoff."""
        simple = self._simple_root_where(sort_params)
        if simple is None:
            return None
        base_where, narrow_scope, params = simple
        single_project = len(self.scope_projects) == 1
        page_limit = self.page_size
        page_offset = self.page_number * self.page_size
        target_k = page_offset + page_limit
        overfetch = max(target_k * 4, 256)
        params["page_limit"] = page_limit
        params["page_offset"] = page_offset
        params["topk_overfetch"] = overfetch
        place = "tuple(start_ns, span_id)"
        proj_sel = "any(project_id) AS project_id" if single_project else "project_id"
        group_keys = "trace_id" if single_project else "project_id, trace_id"
        cutoff_cmp = (
            "s0 > (SELECT min(s0) FROM cand_raw)"
            if word == "DESC"
            else "s0 < (SELECT max(s0) FROM cand_raw)"
        )
        # Note: single-column ``ORDER BY {sort_col} {word} LIMIT`` (no start_ns
        # tiebreaker) is required to hit ``try_vectorized_span_scan`` Top-K!
        sql = f"""WITH unmarked_check AS (
            SELECT count() AS n FROM spans
            WHERE {narrow_scope} AND {ROOT_MARK_SQL} IS NULL
        ), cand_raw AS (
            SELECT project_id, trace_id, span_id, start_ns, {sort_col} AS s0 FROM (
                SELECT * FROM (
                    SELECT project_id, trace_id, span_id, start_ns, {sort_col} FROM spans
                    WHERE {base_where} AND {ROOT_MARK_SQL} = '1'
                    ORDER BY {sort_col} {word} LIMIT {{topk_overfetch:UInt64}}
                ) AS arm_0
                UNION ALL
                SELECT * FROM (
                    SELECT project_id, trace_id, span_id, start_ns, {sort_col} FROM spans
                    WHERE (SELECT n FROM unmarked_check) > 0 AND {base_where}
                      AND {ROOT_MARK_SQL} IS NULL AND parent_span_id IS NULL
                    ORDER BY {sort_col} {word} LIMIT {{topk_overfetch:UInt64}}
                ) AS arm_1
            ) AS u ORDER BY {sort_col} {word} LIMIT {{topk_overfetch:UInt64}}
        ), cand_dedup AS (
            SELECT {proj_sel}, trace_id,
                argMin(span_id, {place}) AS root_id,
                min(start_ns) AS root_ns,
                tupleElement(argMin(tuple(s0), {place}), 1) AS s0
            FROM (
                SELECT project_id, trace_id, span_id, start_ns, {sort_col} AS s0 FROM spans
                WHERE {base_where} AND trace_id IN (SELECT trace_id FROM cand_raw)
                  AND {ROOT_MARK_SQL} = '1'
                UNION ALL
                SELECT project_id, trace_id, span_id, start_ns, {sort_col} AS s0 FROM spans
                WHERE (SELECT n FROM unmarked_check) > 0 AND {base_where}
                  AND trace_id IN (SELECT trace_id FROM cand_raw)
                  AND {ROOT_MARK_SQL} IS NULL AND parent_span_id IS NULL
            ) AS cand_roots
            GROUP BY {group_keys}
        ), fast_ok AS (
            SELECT if(
                (SELECT count() FROM cand_raw) < {{topk_overfetch:UInt64}}
                OR (SELECT count() FROM cand_dedup WHERE {cutoff_cmp}) >= {{page_limit:UInt64}} + {{page_offset:UInt64}},
                1, 0
            ) AS ok
        ), fallback_dedup AS (
            SELECT {proj_sel}, trace_id,
                argMin(span_id, {place}) AS root_id,
                min(start_ns) AS root_ns,
                tupleElement(argMin(tuple(s0), {place}), 1) AS s0
            FROM (
                SELECT project_id, trace_id, span_id, start_ns, {sort_col} AS s0 FROM spans
                WHERE (SELECT ok FROM fast_ok) = 0 AND {base_where} AND {ROOT_MARK_SQL} = '1'
                UNION ALL
                SELECT project_id, trace_id, span_id, start_ns, {sort_col} AS s0 FROM spans
                WHERE (SELECT ok FROM fast_ok) = 0 AND (SELECT n FROM unmarked_check) > 0
                  AND {base_where} AND {ROOT_MARK_SQL} IS NULL AND parent_span_id IS NULL
            ) AS every_root
            GROUP BY {group_keys}
        )
        SELECT r.project_id AS project_id, r.trace_id AS trace_id,
            r.root_id AS span_id, r.root_ns AS start_ns
        FROM (
            SELECT * FROM cand_dedup WHERE (SELECT ok FROM fast_ok) = 1
            UNION ALL
            SELECT * FROM fallback_dedup WHERE (SELECT ok FROM fast_ok) = 0
        ) AS r
        ORDER BY r.s0 {word} NULLS LAST, start_ns DESC, trace_id DESC
        LIMIT {{page_limit:UInt64}} OFFSET {{page_offset:UInt64}}"""  # noqa: S608
        return sql, params

    def _topk_usage_desc_sorted_query(
        self,
        sort_params: Sequence[Mapping[str, Any]],
        column: str,
        sql_col: str,
    ) -> tuple[str, Row] | None:
        """Fast single-statement Path 4.6 Top-K pushdown for single-project
        ``ORDER BY cost/prompt_tokens/completion_tokens DESC`` on Observe trace
        lists. Sums raw usage per ``trace_id`` (Path 4.6), computes exact
        billable usage + earliest roots only for the top candidates, and falls
        back inside the same statement if negative values or wrapper deductions
        prevent proving completeness."""
        if len(self.scope_projects) != 1:
            return None
        simple = self._simple_root_where(sort_params)
        if simple is None:
            return None
        base_where, narrow_scope, params = simple
        near_scope = self.nearby_scope()
        # ``nearby_scope()`` populated ``near_ns`` and ``near_end_ns`` in ``self.params``.
        params.update(self.params)
        page_limit = self.page_size
        page_offset = self.page_number * self.page_size
        target_k = page_offset + page_limit
        overfetch = max(target_k * 8, 500)
        params["page_limit"] = page_limit
        params["page_offset"] = page_offset
        params["cost_overfetch"] = overfetch
        place = "tuple(start_ns, span_id)"
        shown = (
            f"if(u.unpriced > 0, NULL, u.u_{sql_col})"
            if column == "cost"
            else f"u.u_{sql_col}"
        )
        cand_totals = trace_totals_sql(
            [sql_col],
            f"{near_scope} AND trace_id IN (SELECT trace_id FROM cand_roots)",
            single_project=True,
            plain_scope=near_scope,
        )
        full_totals = trace_totals_sql(
            [sql_col],
            f"(SELECT ok FROM fast_ok) = 0 AND {near_scope}",
            single_project=True,
        )
        sql = f"""WITH unmarked_check AS (
            SELECT count() AS n FROM spans
            WHERE {narrow_scope} AND {ROOT_MARK_SQL} IS NULL
        ), neg_check AS (
            SELECT count() AS n FROM spans WHERE {near_scope} AND {sql_col} < 0
        ), cand_usage AS (
            SELECT trace_id, sum({sql_col}) AS raw_total FROM spans
            WHERE {near_scope}
            GROUP BY trace_id
            ORDER BY raw_total DESC
            LIMIT {{cost_overfetch:UInt64}}
        ), cand_roots AS (
            SELECT any(project_id) AS project_id, trace_id,
                argMin(span_id, {place}) AS root_id,
                min(start_ns) AS root_ns
            FROM (
                SELECT project_id, trace_id, span_id, start_ns FROM spans
                WHERE {base_where} AND trace_id IN (SELECT trace_id FROM cand_usage)
                  AND {ROOT_MARK_SQL} = '1'
                UNION ALL
                SELECT project_id, trace_id, span_id, start_ns FROM spans
                WHERE (SELECT n FROM unmarked_check) > 0 AND {base_where}
                  AND trace_id IN (SELECT trace_id FROM cand_usage)
                  AND {ROOT_MARK_SQL} IS NULL AND parent_span_id IS NULL
            ) AS cr
            GROUP BY trace_id
        ), cand_ranked AS (
            SELECT r.project_id AS project_id, r.trace_id AS trace_id,
                r.root_id AS span_id, r.root_ns AS start_ns,
                {shown} AS total
            FROM cand_roots AS r
            LEFT JOIN {cand_totals} AS u ON u.u_trace_id = r.trace_id
        ), fast_ok AS (
            SELECT if(
                (SELECT n FROM neg_check) = 0 AND (
                    (SELECT count() FROM cand_usage) < {{cost_overfetch:UInt64}}
                    OR (SELECT count() FROM cand_ranked
                        WHERE total IS NOT NULL
                          AND total > (SELECT min(raw_total) FROM cand_usage))
                        >= {{page_limit:UInt64}} + {{page_offset:UInt64}}
                ), 1, 0
            ) AS ok
        ), fallback_ranked AS (
            SELECT r.project_id AS project_id, r.trace_id AS trace_id,
                r.root_id AS span_id, r.root_ns AS start_ns,
                {shown} AS total
            FROM (
                SELECT any(project_id) AS project_id, trace_id,
                    argMin(span_id, {place}) AS root_id,
                    min(start_ns) AS root_ns
                FROM (
                    SELECT project_id, trace_id, span_id, start_ns FROM spans
                    WHERE (SELECT ok FROM fast_ok) = 0 AND {base_where}
                      AND {ROOT_MARK_SQL} = '1'
                    UNION ALL
                    SELECT project_id, trace_id, span_id, start_ns FROM spans
                    WHERE (SELECT ok FROM fast_ok) = 0 AND (SELECT n FROM unmarked_check) > 0
                      AND {base_where} AND {ROOT_MARK_SQL} IS NULL AND parent_span_id IS NULL
                ) AS fr
                GROUP BY trace_id
            ) AS r
            LEFT JOIN {full_totals} AS u ON u.u_trace_id = r.trace_id
        )
        SELECT project_id, trace_id, span_id, start_ns FROM (
            SELECT * FROM cand_ranked WHERE (SELECT ok FROM fast_ok) = 1
            UNION ALL
            SELECT * FROM fallback_ranked WHERE (SELECT ok FROM fast_ok) = 0
        ) AS ranked
        ORDER BY total DESC NULLS LAST, start_ns DESC, trace_id DESC
        LIMIT {{page_limit:UInt64}} OFFSET {{page_offset:UInt64}}"""  # noqa: S608
        return sql, params

    def sorted_query(self, sort_params: Sequence[Mapping[str, Any]]) -> tuple[str, Row]:
        """A numbered page in the order of these columns: each is of the root,
        or, where the list shows a trace's usage, its total. A row without a
        value comes last; ties, and a list with no order, are newest first."""
        if len(sort_params) == 1:
            only = sort_params[0]
            col = str(only.get("column_id") or only.get("columnId") or "")
            direction = str(only.get("direction") or only.get("order") or "desc").lower()
            word = "ASC" if direction.startswith("asc") else "DESC"
            if self.USAGE_TOTALS and col in _TOPK_USAGE_DESC_SORTS and word == "DESC":
                if fast := self._topk_usage_desc_sorted_query(
                    sort_params, col, _TOPK_USAGE_DESC_SORTS[col]
                ):
                    return fast
            elif col in _TOPK_ROOT_SORTS or (
                not self.USAGE_TOTALS and col in _TOPK_NON_USAGE_ROOT_SORTS
            ):
                sql_col = _TOPK_ROOT_SORTS.get(col) or _TOPK_NON_USAGE_ROOT_SORTS[col]
                if fast := self._topk_root_sorted_query(sort_params, sql_col, word):
                    return fast

        single_project = len(self.scope_projects) == 1
        joins, order, of_root = "", [], []
        for item in sort_params:
            column = str(item.get("column_id") or item.get("columnId") or "")
            direction = str(item.get("direction") or item.get("order") or "desc").lower()
            word = "ASC" if direction.startswith("asc") else "DESC"
            name = f"s{len(order)}"
            if self.USAGE_TOTALS and column in USAGE_COLUMNS:
                on = (
                    f"{name}.u_trace_id = r.trace_id"
                    if single_project
                    else f"{name}.u_trace_id = r.trace_id AND {name}.u_project_id = r.project_id"
                )
                joins += f" LEFT JOIN ({self.usage_sql(column)}) AS {name} ON {on}"
                order.append(f"{name}.total {word} NULLS LAST")
            elif column in _ROOT_SORTS:
                of_root.append((name, _ROOT_SORTS[column]))
                order.append(f"r.{name} {word} NULLS LAST")
            else:
                raise UnsupportedFilterShapeError(f"cannot sort by {column!r}")
        # Last, so its parameters hold what the usage relations bound.
        roots, params = self._sorted_roots(
            sort_params, "project_id, trace_id, span_id, start_ns", of_root
        )
        params["page_limit"] = self.page_size
        params["page_offset"] = self.page_number * self.page_size
        # A trace with several roots takes one place of the page. In a tuple,
        # since argMin passes over a root whose value is NULL.
        place = "tuple(start_ns, span_id)"
        kept = "".join(
            f", tupleElement(argMin(tuple({name}), {place}), 1) AS {name}"
            for name, _ in of_root
        )
        proj_sel = "any(project_id) AS project_id" if single_project else "project_id"
        group_keys = "trace_id" if single_project else "project_id, trace_id"
        one_root = (
            f"SELECT {proj_sel}, trace_id, argMin(span_id, {place}) AS root_id, "  # noqa: S608
            f"min(start_ns) AS root_ns{kept} "
            f"FROM ({roots}) AS every_root GROUP BY {group_keys}"
        )
        return (
            "SELECT r.project_id AS project_id, r.trace_id AS trace_id, "  # noqa: S608
            "r.root_id AS span_id, r.root_ns AS start_ns "
            f"FROM ({one_root}) AS r{joins} "
            f"ORDER BY {', '.join([*order, 'start_ns DESC', 'trace_id DESC'])} "
            "LIMIT {page_limit:UInt64} OFFSET {page_offset:UInt64}",
            params,
        )

    def count_query(
        self, sort_params: Sequence[Mapping[str, Any]] = ()
    ) -> tuple[str, Row]:
        """The exact number of traces of the request, or of its sorted list."""
        if simple := self._simple_root_where(sort_params):
            base_where, narrow_scope, params = simple
            if len(self.scope_projects) == 1:
                fast_arm = (
                    "SELECT uniqExact(trace_id) AS total FROM spans "  # noqa: S608
                    f"WHERE (SELECT n FROM unmarked_check) = 0 AND {base_where} "
                    f"AND {ROOT_MARK_SQL} = '1'"
                )
                slow_arm = (
                    "SELECT uniqExact(trace_id) AS total FROM ("  # noqa: S608
                    "SELECT trace_id FROM spans "
                    f"WHERE (SELECT n FROM unmarked_check) > 0 AND {base_where} "
                    f"AND {ROOT_MARK_SQL} = '1' "
                    "UNION ALL "
                    "SELECT trace_id FROM spans "
                    f"WHERE (SELECT n FROM unmarked_check) > 0 AND {base_where} "
                    f"AND {ROOT_MARK_SQL} IS NULL AND parent_span_id IS NULL"
                    ") AS roots"
                )
            else:
                fast_arm = (
                    "SELECT ifNull(sum(cnt), 0) AS total FROM ("  # noqa: S608
                    "SELECT project_id, uniqExact(trace_id) AS cnt FROM spans "
                    f"WHERE (SELECT n FROM unmarked_check) = 0 AND {base_where} "
                    f"AND {ROOT_MARK_SQL} = '1' GROUP BY project_id"
                    ") AS by_project"
                )
                slow_arm = (
                    "SELECT uniqExact(tuple(project_id, trace_id)) AS total FROM ("  # noqa: S608
                    "SELECT project_id, trace_id FROM spans "
                    f"WHERE (SELECT n FROM unmarked_check) > 0 AND {base_where} "
                    f"AND {ROOT_MARK_SQL} = '1' "
                    "UNION ALL "
                    "SELECT project_id, trace_id FROM spans "
                    f"WHERE (SELECT n FROM unmarked_check) > 0 AND {base_where} "
                    f"AND {ROOT_MARK_SQL} IS NULL AND parent_span_id IS NULL"
                    ") AS roots"
                )
            sql = (
                "WITH unmarked_check AS ("  # noqa: S608
                f"SELECT count() AS n FROM spans WHERE {narrow_scope} AND {ROOT_MARK_SQL} IS NULL"
                ") "
                f"SELECT sum(total) AS total FROM ({fast_arm} UNION ALL {slow_arm}) AS counted"
            )
            return sql, params
        sql, params = self._sorted_roots(
            sort_params, "project_id, trace_id, span_id, start_ns"
        )
        return (
            f"SELECT uniqExact(tuple(project_id, trace_id)) AS total FROM ({sql}) AS roots",  # noqa: S608
            params,
        )

    def totals_query(self) -> tuple[str, Row]:
        """Over every trace of the request: how many, their cost, and the
        averages. A trace's cost and tokens are those of its spans in the window
        that count, as in its row; its latency is that of its root."""
        # ``parent_span_id`` is slow to read: only the roots relation tests it.
        roots, params = self._matching(
            to_ns(self.start_date), to_ns(self.end_date), columns="trace_id, duration_ms"
        )
        scope = (
            f"{self.project_where()} "
            "AND start_ns >= {low_ns:Int64} AND start_ns < {high_ns:Int64}"
        )
        if self.project_version_id:
            params["version_id"] = self.project_version_id
            scope += f" AND {_attr('project_version_id')} = {{version_id:String}}"
        used = trace_totals_sql(
            ["cost_usd", "total_tokens"],
            scope,
            single_project=len(self.scope_projects) == 1,
        )
        return (
            "SELECT count() AS total_traces, sum(u.u_cost_usd) AS total_cost, "  # noqa: S608
            "avg(u.u_cost_usd) AS avg_cost, avg(u.u_total_tokens) AS avg_tokens, "
            "avg(r.trace_latency) AS avg_latency FROM (SELECT trace_id AS root_trace, "
            f"max(ifNull(duration_ms, 0)) AS trace_latency FROM ({roots}) AS roots "
            f"GROUP BY root_trace) AS r INNER JOIN {used} AS u "
            "ON u.u_trace_id = r.root_trace",
            params,
        )


class ObserveTraceViewListBuilder(TraceViewListBuilder):
    """The Observe trace list, whose cost and tokens are the trace's totals."""

    USAGE_TOTALS = True


class VoiceViewListBuilder(TraceViewListBuilder):
    """The call list: the traces whose root is a conversation."""

    def _extra_filters(self) -> list[Row]:
        simulator = {
            "exclude": [VOICE_CALL_SIMULATOR_EXCLUSION_FILTER],
            "only": [VOICE_CALL_SIMULATOR_ONLY_FILTER],
        }.get(self.simulation_filter, [])
        return [VOICE_CALL_ROOT_FILTER, *simulator]

    @staticmethod
    def is_simulator_call(
        raw_log: Mapping[str, Any],
        provider: str,
        *,
        span_attributes: Mapping[str, Any] | None = None,
        resource_attributes: Mapping[str, Any] | None = None,
    ) -> bool:
        """``simulator_call_sql`` in Python, on a call as it is served. It also
        knows a number written with spaces or brackets."""
        from tracer.services.simulation_visibility import is_marked_span_attributes
        from tracer.services.simulator_phones import (
            SIMULATOR_PHONE_NUMBERS,
            all_simulator_phone_numbers,
            normalize_phone_number,
        )

        if is_marked_span_attributes(span_attributes, resource_attributes):
            return True
        phones = {
            normalize_phone_number(number)
            for number in all_simulator_phone_numbers(SIMULATOR_PHONE_NUMBERS)
        } - {""}
        log = raw_log if isinstance(raw_log, Mapping) else {}
        customer = log.get("customer")
        numbers = {
            "vapi": [customer.get("number") if isinstance(customer, Mapping) else None],
            "retell": [log.get("from_number"), log.get("to_number")],
            "bland": [log.get("from"), log.get("to")],
            "twilio": [log.get("from"), log.get("to")],
        }.get(str(provider or "").strip().lower(), [])
        return any(normalize_phone_number(number) in phones for number in numbers)


def read_sorted_page(
    service: TraceViewQueryService,
    builder: TraceViewListBuilder,
    sort_params: Sequence[Mapping[str, Any]],
    *,
    timeout_ms: Callable[[], int],
) -> tuple[ViewQueryResult, int]:
    """``(a numbered page in this order, the exact number of traces)``.
    ``timeout_ms`` says how long each of the three reads may take."""
    sql, params = builder.sorted_query(sort_params)
    ranked = service.run(sql, params, timeout_ms=timeout_ms())
    identities = [
        PageIdentity(
            str(row["project_id"]),
            str(row["trace_id"]),
            str(row["span_id"]),
            int(row["start_ns"]),
        )
        for row in ranked.data
    ]
    rows = builder.hydrate(service.reader(timeout_ms()), identities)
    sql, params = builder.count_query(sort_params)
    counted = service.run(sql, params, timeout_ms=timeout_ms())
    total = int(counted.data[0]["total"]) if counted.data else 0
    elapsed = ranked.query_time_ms + counted.query_time_ms
    return ViewQueryResult(rows, len(rows), elapsed, 3 if identities else 2), total


def view_cursor_supported(
    filters: list[Row], *, grain: str, project_ids: Sequence[str]
) -> bool:
    """Whether a cursor can carry a list with these filters: it can carry every
    filter the list can state. One over evals, annotations or tags is checked
    when the page is read, since stating it reads what the project holds."""
    related = {"EVAL_METRIC", "ANNOTATION"}
    names = {"has_eval", "has_annotation", "my_annotations", "annotator", "tag", "tags"}
    cls = SpanViewListBuilder if grain == "span" else TraceViewListBuilder
    try:
        validate_skill_filter_groups(filters)
        cls(project_ids=list(project_ids), filters=filters)
        for item in filters:
            if not isinstance(item, dict):
                return False
            config = _filter_config(item)
            kind = str(config.get("col_type") or config.get("colType") or "").upper()
            named = kind != "SPAN_ATTRIBUTE" and _column_id(item) in names
            if not (kind in related or named or is_skill_filter(item)):
                ViewFilterCompiler(cls(project_ids=list(project_ids))).add(item)
    except (TypeError, ValueError):
        return False
    return True


# -- a page's own rows ----------------------------------------------------------------------

_CONTENT_FIELDS = (
    "input",
    "output",
    "attrs_string",
    "attrs_number",
    "attrs_bool",
    "attributes_extra",
    "metadata",
    "resource_attrs",
)


def _by_project(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["project_id"]), []).append(row)
    return grouped


def read_page_content(
    service: TraceViewQueryService,
    rows: Sequence[Mapping[str, Any]],
    *,
    timeout_ms: int | None = None,
) -> list[Row]:
    """The content of the spans a page shows. Every row must have been read:
    a page with a missing one raises ``PageContentIncomplete``.

    ``has_resource_mark`` says that the span's resource names a simulation. It
    starts the recording check; the views never serve it.
    """
    from tracer.services.simulation_recordings import recording_resource_marks

    reader = service.reader(timeout_ms)
    found: list[Row] = []
    for project, members in _by_project(rows).items():
        wanted = [
            {
                "project_id": project,
                "trace_id": str(row["trace_id"]),
                "id": str(row.get("root_span_id") or row["id"]),
            }
            for row in members
        ]
        scope = SpanReadScope.of(project_id=project)
        found.extend(reader.load(scope, wanted, _CONTENT_FIELDS))
    if len(found) != len(rows):
        raise PageContentIncomplete("a listed span is gone")
    for row in found:
        marks = recording_resource_marks(row.pop("resource_attrs"))
        row["has_resource_mark"] = 0 if marks is None else 1
    return found


class PageContentIncomplete(RuntimeError):
    """A span of the page was deleted between the page and its content."""


def read_trace_page_content(
    service: TraceViewQueryService,
    rows: Sequence[Mapping[str, Any]],
    *,
    rollup: bool = True,
    timeout_ms: int | None = None,
) -> list[Row]:
    """``read_page_content`` of the roots, with each trace's tags and, with
    ``rollup``, what its row shows of its other spans (``apply_trace_rollup``)."""
    content = read_page_content(service, rows, timeout_ms=timeout_ms)
    tags = read_trace_tags(service, rows, timeout_ms=timeout_ms)
    for row in content:
        row["trace_tags"] = tags.get((row["project_id"], row["trace_id"]), "[]")
    if rollup:
        rolled = read_trace_rollups(service, content, timeout_ms=timeout_ms)
        for row in content:
            row.update(rolled.get((row["project_id"], row["trace_id"]), {}))
    return content


def read_trace_tags(
    service: TraceViewQueryService,
    rows: Sequence[Mapping[str, Any]],
    *,
    timeout_ms: int | None = None,
) -> dict[tuple[str, str], str]:
    """``{(project, trace): the tags it shows}`` as JSON text."""
    shown: dict[tuple[str, str], str] = {}
    for project, members in _by_project(rows).items():
        ids = _ids(row["trace_id"] for row in members)
        for batch in batches(ids, _ID_BATCH):
            for row in service.run(
                "SELECT trace_id, tags FROM curated_traces "
                "WHERE project_id = {project_id:String} AND is_deleted = 0 "
                "AND trace_id IN {trace_ids:Array(String)}",
                {"project_id": project, "trace_ids": batch},
                timeout_ms=timeout_ms,
            ).data:
                shown[(project, str(row["trace_id"]))] = row["tags"] or "[]"
            sql, params = build_saved_tags_query(
                project_id=project, entity_type=ENTITY_TRACE, entity_ids=batch
            )
            saved = service.execute(sql, params, timeout_ms=timeout_ms).rows
            for trace_id, tags in saved_tags_from_rows(saved).items():
                shown[(project, trace_id)] = tags_to_text(tags)
    return shown


_ROLLUP_FIELDS = (
    "name",
    "start_time",
    "kind",
    "status",
    "model",
    "provider",
    "cost",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "operation",
    "contribution",
    "usage_scope",
)


def read_trace_rollups(
    service: TraceViewQueryService,
    roots: Sequence[Mapping[str, Any]],
    *,
    timeout_ms: int | None = None,
) -> dict[tuple[str, str], Row]:
    """What each trace used, over every live span of it, and, for a trace whose
    root has no content, the input of its first model call and the output of its
    last. ``roots`` hold ``input`` and ``output``."""
    reader = service.reader(timeout_ms)
    out: dict[tuple[str, str], Row] = {}
    for project, members in _by_project(roots).items():
        scope = SpanReadScope.of(project_id=project)
        ids = _ids(row["trace_id"] for row in members)
        by_trace: dict[str, list[Row]] = {}
        for row in reader.index(scope, "trace_id", ids, fields=_ROLLUP_FIELDS):
            by_trace.setdefault(row["trace_id"], []).append(row)
        parents = _summary_parents(reader, scope, by_trace)
        for trace_id, spans in by_trace.items():
            for span in spans:
                span["parent_span_id"] = parents.get((trace_id, span["id"]), "")
            out[(project, trace_id)] = _rollup(spans)
        bare = [
            str(row["trace_id"])
            for row in members
            if _blank(row.get("input")) and _blank(row.get("output"))
        ]
        for trace_id, texts in _model_call_texts(service, project, bare, timeout_ms).items():
            if (project, trace_id) in out:
                out[(project, trace_id)].update(texts)
    return out


def _summary_parents(
    reader: TrajectDbSpanReader, scope: SpanReadScope, by_trace: Mapping[str, list[Row]]
) -> dict[tuple[str, str], str]:
    """Parents of the spans of traces that may hold a summary of their calls.
    Only those need them, and a parent is slow to read."""
    from tracer.services.trajectdb.span_reader import _is_usage_summary

    spans = [
        span
        for members in by_trace.values()
        if any(_is_usage_summary(span) for span in members)
        for span in members
    ]
    if not spans:
        return {}
    rows = reader.load(scope, spans, ["parent_span_id"])
    return {(row["trace_id"], row["id"]): row["parent_span_id"] for row in rows}


def _rollup(spans: list[Row]) -> Row:
    spans.sort(key=lambda span: (span["start_time"], span["id"]))
    counted, unpriced = billable_spans(spans)
    calls = [span for span in spans if span["kind"] == "LLM"]
    tools = [span for span in spans if span["kind"] == "TOOL"]
    return {
        "trace_rollup_present": 1,
        "trace_rollup_cost": (
            None if unpriced else math.fsum(span["cost"] or 0.0 for span in counted)
        ),
        "trace_rollup_cost_unknown": int(unpriced),
        "trace_rollup_source_summary_present": int(
            any(
                span["contribution"] == "none" and span["usage_scope"] == "turn"
                for span in spans
            )
        ),
        "trace_rollup_request_count": sum(
            span["contribution"] != "none" for span in calls
        ),
        "trace_rollup_total_tokens": sum(span["total_tokens"] for span in counted),
        "trace_rollup_prompt_tokens": sum(span["prompt_tokens"] for span in counted),
        "trace_rollup_completion_tokens": sum(
            span["completion_tokens"] for span in counted
        ),
        "first_llm_model": next((s["model"] for s in calls if s["model"]), ""),
        "first_llm_provider": next((s["provider"] for s in calls if s["provider"]), ""),
        "trace_rollup_tool_count": len(tools),
        "trace_rollup_failed_tool_count": sum(
            span["status"].upper() == "ERROR" for span in tools
        ),
    }


def _model_call_texts(
    service: TraceViewQueryService,
    project: str,
    trace_ids: Sequence[str],
    timeout_ms: int | None,
) -> dict[str, Row]:
    texts: dict[str, Row] = {}
    for batch in batches(_ids(trace_ids), 200):
        for row in service.run(
            "SELECT trace_id, "
            "argMinIf(input, tuple(start_ns, span_id), ifNull(input, '') != '') "
            "AS first_llm_input, "
            "argMaxIf(output, tuple(start_ns, span_id), ifNull(output, '') != '') "
            "AS last_llm_output "
            "FROM spans WHERE project_id = {project_id:String} AND is_deleted = 0 "
            "AND trace_id IN {trace_ids:Array(String)} AND kind = 'LLM' "
            "GROUP BY trace_id",
            {"project_id": project, "trace_ids": batch},
            timeout_ms=timeout_ms,
        ).data:
            texts[str(row.pop("trace_id"))] = {k: v or "" for k, v in row.items()}
    return texts


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def apply_trace_rollup(row: Row, rollup: Mapping[str, Any]) -> None:
    """Fill one trace-list row from its trace's rollup, in place.

    Tokens and cost become the trace's. Input and output are the root's; only a
    root with neither takes those of the trace's model calls. A cost with an
    unknown part is no price: ``cost_status`` tells it from a free trace.
    """
    if not rollup.get("trace_rollup_present"):
        return
    for column in ("cost", "total_tokens", "prompt_tokens", "completion_tokens"):
        value = rollup.get(f"trace_rollup_{column}")
        if value is not None:
            row[column] = value
    if rollup.get("trace_rollup_cost_unknown"):
        row.update(cost=None, cost_status="unknown", price_known=False)
    elif rollup.get("trace_rollup_cost") is not None:
        row.update(cost_status="known", price_known=True)
    coverage = capture_coverage(
        source_summary_present=bool(rollup.get("trace_rollup_source_summary_present")),
        request_count=int(rollup.get("trace_rollup_request_count") or 0),
    )
    if coverage is not None:
        row["capture_coverage"] = coverage
    else:
        row.pop("capture_coverage", None)
    if _blank(row.get("input")) and _blank(row.get("output")):
        first, last = rollup.get("first_llm_input"), rollup.get("last_llm_output")
        if not (_blank(first) and _blank(last)):
            row["input"], row["output"] = first or "", last or ""
    for column in ("model", "provider"):
        value = rollup.get(f"first_llm_{column}")
        if _blank(row.get(column)) and not _blank(value):
            row[column] = value
    tools = int(rollup.get("trace_rollup_tool_count") or 0)
    if tools and tools == int(rollup.get("trace_rollup_failed_tool_count") or 0):
        row["status"] = "ERROR"


def capture_coverage(
    *, source_summary_present: bool, request_count: int
) -> Row | None:
    """What a trace's source captured of its requests, when the source sent only
    a summary of a turn: then the requests that were made are not known."""
    if not source_summary_present:
        return None
    return {
        "scope": "observed_requests",
        "source_summary_present": True,
        "request_count": int(request_count),
        "coverage_unknown": True,
    }


# The stored text, which the server does not complete with other attributes.
_STORED_EXTRA = "concat(attributes_extra, '')"


def read_attribute_values(
    service: TraceViewQueryService,
    trace_identities: Iterable[tuple[str, str]],
    keys: Sequence[str],
    *,
    timeout_ms: int | None = None,
) -> list[Row]:
    """The value of each key in each trace. ``attribute_value_json`` keeps its type.

    A span's own value comes before one that may be its resource's. Among values
    of one rank the latest live span's is taken, by start and then by span id.

    Rank 1: a key of the stored ``attributes_extra``, which is proven to be the
    span's whatever the resource holds, and a plain value that differs from the
    one in ``resource_attrs``.
    Rank 0: a plain value equal to the one in ``resource_attrs``.

    TrajectDB 1.14.2 merges the resource's scalars into ``attributes`` and into
    every typed map of it. So a plain value that the span itself sent, equal to
    its resource's, cannot be told from a copy: it has rank 0, also when its span
    is the latest. Only a mark made at write time could tell them apart.

    When a key is not in ``attributes_extra``, the server answers ``JSONHas`` and
    ``JSONExtractRaw`` over that column from the merged attributes as well. Over
    ``concat(attributes_extra, '')`` they read the stored text alone."""
    # The server keeps its own columns among the attributes; they are not ones.
    keys = [key for key in dict.fromkeys(keys) if key not in _COLUMNS_AMONG_ATTRIBUTES]
    by_project: dict[str, list[str]] = {}
    for project, trace in trace_identities:
        by_project.setdefault(str(project), []).append(str(trace))
    newest: dict[tuple[str, str, str], tuple[tuple[int, int, str], str]] = {}
    for project, ids in by_project.items() if keys else ():
        params: Row = {"project_id": project}
        columns, present = [], []
        for number, key in enumerate(keys):
            params[f"key_{number}"] = key
            name = f"{{key_{number}:String}}"
            columns.append(f"attributes[{name}] AS plain_{number}")
            columns.append(f"JSONHas({_STORED_EXTRA}, {name}) AS has_extra_{number}")
            columns.append(f"JSONExtractRaw({_STORED_EXTRA}, {name}) AS json_{number}")
            columns.append(f"JSONExtractRaw(resource_attrs, {name}) AS res_{number}")
            present.append(f"attributes[{name}] IS NOT NULL")
            present.append(f"JSONHas(attributes_extra, {name})")
        for batch in batches(_ids(ids), 200):
            result = service.run(
                f"SELECT trace_id, span_id, start_ns, {', '.join(columns)} FROM spans "  # noqa: S608
                "WHERE project_id = {project_id:String} AND is_deleted = 0 "
                "AND trace_id IN {trace_ids:Array(String)} "
                f"AND ({' OR '.join(present)}) LIMIT {MAX_PAGE_ATTRIBUTE_ROWS + 1}",
                {**params, "trace_ids": batch},
                timeout_ms=timeout_ms,
                max_rows=MAX_PAGE_ATTRIBUTE_ROWS,
            )
            for row in result.data:
                start_ns, span_id = int(row["start_ns"]), str(row["span_id"])
                for number, key in enumerate(keys):
                    candidate = _attribute_candidate(
                        row[f"has_extra_{number}"],
                        row[f"json_{number}"],
                        row[f"plain_{number}"],
                        row[f"res_{number}"],
                    )
                    if candidate is None:
                        continue
                    source_rank, value = candidate
                    place = (source_rank, start_ns, span_id)
                    identity = (project, str(row["trace_id"]), key)
                    held = newest.get(identity)
                    if held is None or place > held[0]:
                        newest[identity] = (place, value)
    return [
        {
            "project_id": project,
            "trace_id": trace,
            "attribute_key": key,
            "attribute_value_json": value,
        }
        for (project, trace, key), (_, value) in newest.items()
    ]


def _json_equal_strict(left: Any, right: Any) -> bool:
    """Whether two decoded JSON values are the same at every depth. ``1`` is
    ``1.0``, but a boolean is never a number, which ``==`` takes it for.

    Without recursion: the sender chooses how deep a value is."""
    pending = [(left, right)]
    while pending:
        one, other = pending.pop()
        if isinstance(one, dict) and isinstance(other, dict):
            if one.keys() != other.keys():
                return False
            pending.extend((value, other[key]) for key, value in one.items())
        elif isinstance(one, list) and isinstance(other, list):
            if len(one) != len(other):
                return False
            pending.extend(zip(one, other, strict=True))
        elif isinstance(one, bool) or isinstance(other, bool):
            if one is not other:
                return False
        elif isinstance(one, (int, float)) and isinstance(other, (int, float)):
            if one != other:
                return False
        elif type(one) is not type(other) or one != other:
            return False
    return True


# ``json.loads`` raises more than its own ``ValueError``: a plain one for a number
# of too many digits, and ``RecursionError`` for a value that is too deep.
_UNDECODABLE = (TypeError, ValueError, RecursionError)


def _matches_resource_value(plain: Any, resource: Any) -> bool:
    """Whether ``plain`` may be a copy of the raw JSON value in ``resource_attrs``.

    An object or a list is also compared with a text that holds its JSON. A value
    past what can be decoded, and so not told apart, counts as a copy: this only
    ranks candidates, and never fails the read."""
    if not isinstance(resource, str) or not resource:
        return False
    try:
        held = json.loads(resource)
    except _UNDECODABLE:
        return True
    if isinstance(plain, str) and isinstance(held, (dict, list)):
        text, container = plain, held
    elif isinstance(held, str) and isinstance(plain, (dict, list)):
        text, container = held, plain
    else:
        return _json_equal_strict(plain, held)
    # Any other text is not its JSON, which is known without decoding it.
    if not text.lstrip().startswith("{" if isinstance(container, dict) else "["):
        return False
    try:
        return _json_equal_strict(json.loads(text), container)
    except json.JSONDecodeError:
        return False
    except _UNDECODABLE:
        return True


def _attribute_candidate(
    has_extra: Any, structured: Any, plain: Any, resource: Any
) -> tuple[int, str] | None:
    """``(source_rank, json_value)`` of one span, None when it has no value. The
    ranks are those of ``read_attribute_values``."""
    if has_extra:
        # Not decoded here: the reader of the value refuses invalid JSON.
        return 1, str(structured)
    value = _attribute_json(plain)
    if value is None:
        return None
    return (0 if _matches_resource_value(plain, resource) else 1), value


def _attribute_json(plain: Any) -> str | None:
    if plain is None:
        return None
    if isinstance(plain, float) and not math.isfinite(plain):
        return "null"
    if isinstance(plain, float) and plain.is_integer() and abs(plain) < 2**53:
        plain = int(plain)
    return json.dumps(plain, ensure_ascii=False)


def read_trace_users(
    service: TraceViewQueryService,
    trace_identities: Iterable[tuple[str, str]],
    *,
    timeout_ms: int | None = None,
) -> ViewQueryResult:
    """The user of each trace: that of its earliest span that has one."""
    from tracer.services.trajectdb.end_user_dict_reader import resolve_user_ids

    reader = service.reader(timeout_ms)
    by_project: dict[str, list[str]] = {}
    for project, trace in trace_identities:
        by_project.setdefault(str(project), []).append(str(trace))
    data: list[Row] = []
    for project, ids in by_project.items():
        first: dict[str, tuple[Any, str]] = {}
        scope = SpanReadScope.of(project_id=project)
        for row in reader.index(scope, "trace_id", _ids(ids), fields=["end_user_id"]):
            if row["end_user_id"]:
                place = (row["start_time"], row["end_user_id"])
                first[row["trace_id"]] = min(first.get(row["trace_id"], place), place)
        names = resolve_user_ids({user for _, user in first.values()}, project_ids=[project])
        data.extend(
            {"project_id": project, "trace_id": trace, "user_id": names.get(user)}
            for trace, (_, user) in first.items()
            if names.get(user)
        )
    return ViewQueryResult(data, len(data), 0.0, 2 * len(by_project))


# -- eval and annotation cells ---------------------------------------------------------------

_EVAL_COLUMNS = (
    "id, trace_id, observation_span_id, custom_eval_config_id, output_float, "
    "output_bool, output_str, output_str_list, error, status, skipped_reason, "
    "target_type, created_at"
)
_UNFINISHED = ("pending", "running", "skipped")


def read_page_evals(
    service: TraceViewQueryService,
    *,
    trace_ids: Iterable[Any],
    config_ids: Iterable[Any],
    span_entities: Iterable[tuple[str, str]] | None = None,
    newest_per_span: bool = True,
    timeout_ms: int | None = None,
) -> list[Row]:
    """One row per listed row and config, under the names the cell pivots read.

    ``span_entities`` are the ``(trace, span)`` pairs of a span page. With
    ``newest_per_span`` a span counts once, by its newest completed result.
    """
    traces, configs = _ids(trace_ids), _ids(config_ids)
    if not traces or not configs:
        return []
    entities = None if span_entities is None else set(span_entities)
    rows: list[Row] = []
    for batch in batches(traces, _ID_BATCH):
        rows.extend(
            service.run(
                f"SELECT {_EVAL_COLUMNS} FROM {EVAL_TABLE} "  # noqa: S608
                f"WHERE {EVAL_LIVE_PREDICATE} "
                "AND trace_id IN {trace_ids:Array(String)} "
                "AND custom_eval_config_id IN {config_ids:Array(String)} "
                f"LIMIT {MAX_PAGE_EVAL_ROWS + 1}",
                {"trace_ids": batch, "config_ids": configs},
                timeout_ms=timeout_ms,
                max_rows=MAX_PAGE_EVAL_ROWS,
            ).data
        )
    grouped: dict[tuple[str, ...], list[Row]] = {}
    for row in rows:
        trace, span = str(row["trace_id"]), str(row["observation_span_id"] or "")
        if entities is not None and (trace, span) not in entities:
            continue
        key = (trace, str(row["custom_eval_config_id"]))
        grouped.setdefault(key if entities is None else (*key, span), []).append(row)
    return [
        _eval_cell(key, members, newest_per_span=newest_per_span)
        for key, members in grouped.items()
    ]


def _eval_failed(row: Mapping[str, Any]) -> bool:
    return (
        bool(row["error"]) or row["output_str"] == "ERROR" or row["status"] == "errored"
    )


def _eval_place(row: Mapping[str, Any]) -> tuple[datetime, str]:
    return from_ns(row["created_at"]) or datetime.min.replace(tzinfo=UTC), str(row["id"])


def _eval_cell(key: tuple[str, ...], rows: list[Row], *, newest_per_span: bool) -> Row:
    rows.sort(key=_eval_place)
    done = [
        row for row in rows if not _eval_failed(row) and row["status"] not in _UNFINISHED
    ]
    if newest_per_span:
        done = list({str(row["observation_span_id"]): row for row in done}.values())
    numbers = [
        float(row["output_float"])
        for row in done
        if row["output_float"] is not None and math.isfinite(row["output_float"])
    ]
    verdicts = [bool(row["output_bool"]) for row in done]
    passed = [
        bool(row["output_bool"])
        if row["output_bool"] is not None
        else row["output_float"] >= 0.5
        for row in done
        if row["output_bool"] is not None or row["output_float"] is not None
    ]
    waiting = {name: [r for r in rows if r["status"] == name] for name in _UNFINISHED}
    return {
        "trace_id": key[0],
        "eval_config_id": key[1],
        **({"observation_span_id": key[2]} if len(key) > 2 else {}),
        "avg_score": math.fsum(numbers) / len(numbers) if numbers else None,
        "pass_rate": 100.0 * sum(verdicts) / len(verdicts) if verdicts else None,
        "success_count": len(done),
        "error_count": sum(map(_eval_failed, rows)),
        "eval_count": len(rows),
        "str_lists": [_choices(row) for row in done],
        **{f"{name}_count": len(waiting[name]) for name in _UNFINISHED},
        "skipped_reason": next(
            (r["skipped_reason"] for r in waiting["skipped"] if r["skipped_reason"]), None
        ),
        "pass_count": sum(passed),
        "fail_count": len(passed) - sum(passed),
        "target_type": rows[-1]["target_type"],
    }


def _choices(row: Mapping[str, Any]) -> Any:
    """The labels an eval chose. An older row has one label as plain text."""
    listed = row["output_str_list"]
    if listed not in (None, "", "[]"):
        return listed
    label = row["output_str"]
    if label and not str(label).lstrip().startswith(("{", "[")):
        return [label]
    return "[]"


def read_span_annotations(
    service: TraceViewQueryService,
    span_identities: Iterable[tuple[str, str, str]],
    label_ids: Iterable[Any],
    *,
    unstamped: UnstampedScores | None = None,
    timeout_ms: int | None = None,
) -> list[Row]:
    """The scores of a page's ``(project, trace, span)`` spans, oldest first, so
    the newest of a label is the one a cell keeps. A score belongs to the
    project it names. One that names none is shown only with ``unstamped``, by
    the rule of ``ViewFilterCompiler._unstamped``."""
    traces_of: dict[tuple[str, str], list[str]] = {}
    for project, trace, span in span_identities:
        traces_of.setdefault((project, span), []).append(trace)
    labels = _ids(label_ids)
    if not traces_of or not labels:
        return []
    params = {
        "project_ids": sorted({project for project, _ in traces_of}),
        "label_ids": labels,
    }
    found: list[Row] = []
    for batch in batches(_ids(span for _, span in traces_of), _ID_BATCH):
        found.extend(
            service.run(
                "SELECT id, tracer_project_id, trace_id, observation_span_id, label_id, "  # noqa: S608
                f"value, annotator_id, created_at FROM {ANNOTATION_TABLE} "
                "WHERE tracer_project_id IN {project_ids:Array(String)} "
                "AND NOT ifNull(deleted, false) "
                "AND observation_span_id IN {span_ids:Array(String)} "
                "AND label_id IN {label_ids:Array(String)} "
                f"LIMIT {MAX_PAGE_EVAL_ROWS + 1}",
                {**params, "span_ids": batch},
                timeout_ms=timeout_ms,
                max_rows=MAX_PAGE_EVAL_ROWS,
            ).data
        )
    if unstamped is not None:
        found += _read_unstamped_scores(
            service, traces_of, labels, unstamped, timeout_ms=timeout_ms
        )
    rows: list[Row] = []
    for row in sorted(found, key=_eval_place):
        key = (str(row["tracer_project_id"]), str(row["observation_span_id"]))
        for trace in traces_of.get(key, ()):
            if row["trace_id"] in (None, "", trace):
                rows.append({**row, "trace_id": trace})
    return rows


def _read_unstamped_scores(
    service: TraceViewQueryService,
    span_keys: Iterable[tuple[str, str]],
    labels: Sequence[str],
    scope: UnstampedScores,
    *,
    timeout_ms: int | None,
) -> list[Row]:
    """The scores of these ``(project, span)`` that name no project, each with
    the project that holds its span. One whose span several projects of the
    organization hold is left out."""
    given: list[Row] = []
    span_ids = _ids(span for _, span in span_keys)
    for batch in batches(span_ids, _ID_BATCH):
        given.extend(
            service.run(
                "SELECT id, trace_id, observation_span_id, label_id, value, "  # noqa: S608
                f"annotator_id, created_at FROM {ANNOTATION_TABLE} "
                "WHERE ifNull(tracer_project_id, '') = '' "
                "AND organization_id = {organization_id:String} "
                "AND NOT ifNull(deleted, false) "
                "AND observation_span_id IN {span_ids:Array(String)} "
                "AND label_id IN {label_ids:Array(String)} "
                f"LIMIT {MAX_PAGE_EVAL_ROWS + 1}",
                {
                    "organization_id": scope.organization_id,
                    "label_ids": list(labels),
                    "span_ids": batch,
                },
                timeout_ms=timeout_ms,
                max_rows=MAX_PAGE_EVAL_ROWS,
            ).data
        )
    holders: dict[str, set[tuple[str, str]]] = {}
    for batch in batches(_ids(row["observation_span_id"] for row in given), _ID_BATCH):
        for row in service.run(
            "SELECT project_id, trace_id, span_id FROM spans "
            "WHERE project_id IN {project_ids:Array(String)} AND is_deleted = 0 "
            "AND span_id IN {span_ids:Array(String)}",
            {"project_ids": list(scope.project_ids), "span_ids": batch},
            timeout_ms=timeout_ms,
        ).data:
            held = holders.setdefault(str(row["span_id"]), set())
            held.add((str(row["project_id"]), str(row["trace_id"])))
    owned = []
    for row in given:
        projects = {
            project
            for project, trace in holders.get(str(row["observation_span_id"]), ())
            if row["trace_id"] in (None, "", trace)
        }
        if len(projects) == 1:
            owned.append({**row, "tracer_project_id": projects.pop()})
    return owned


NON_TERMINAL_STATUS_RANK: dict[str, int] = {"pending": 1, "running": 2, "skipped": 3}


def non_terminal_eval_marker(row: Mapping[str, Any]) -> Row | None:
    """The state of a cell with neither a result nor an error; ``None`` when no
    eval ran."""
    for status in ("skipped", "running", "pending"):
        if (row.get(f"{status}_count") or 0) > 0:
            marker: Row = {"status": status}
            if status == "skipped" and row.get("skipped_reason"):
                marker["skipped_reason"] = row["skipped_reason"]
            return marker
    return None


def reads_choice_lists(output_type: str | None) -> bool:
    """Whether ``output_str_list`` holds choices. Pass/Fail and number evals
    write lists there too, so only a choice or an unknown type reads it."""
    kind = _type_word(output_type)
    return kind in {"", "CHOICE", "CHOICES", "DETERMINISTIC"}


def _type_word(output_type: str | None) -> str:
    return (output_type or "").replace("/", "_").replace(" ", "_").upper()


def _label_sets(str_lists: Iterable[Any]) -> list[set[str]]:
    sets = []
    for listed in str_lists:
        if isinstance(listed, str) and listed.startswith("["):
            try:
                listed = json.loads(listed)
            except ValueError:
                continue
        if isinstance(listed, (list, tuple)):
            labels = {str(label) for label in listed if label not in (None, "")}
            if labels:
                sets.append(labels)
    return sets


def per_choice_from_str_lists(
    str_lists: Sequence[Any], output_type: str | None
) -> dict[str, float]:
    """``{choice: % of the results that chose it}``; empty for no choice eval."""
    sets = _label_sets(str_lists) if reads_choice_lists(output_type) else []
    counts: dict[str, int] = {}
    for labels in sets:
        for label in labels:
            counts[label] = counts.get(label, 0) + 1
    return {label: round(100.0 * n / len(sets), 2) for label, n in counts.items()}


def choice_labels(per_choice: Mapping[str, float]) -> list[str]:
    """Chosen labels, the largest share first, ties by label."""
    chosen = [label for label, share in per_choice.items() if share > 0]
    return sorted(chosen, key=lambda label: (-per_choice[label], label))


def _score(value: Any) -> float | None:
    number = isinstance(value, (int, float)) and not isinstance(value, bool)
    return float(value) if number and math.isfinite(value) else None


def eval_count_cell(
    row: Mapping[str, Any], output_type: str | None, declared: Iterable[Any]
) -> tuple[bool, Any]:
    """``(whether there is a cell, the cell)`` of an Observe list: how many
    results passed, failed or chose each label, or the average score."""
    kind = _type_word(output_type)
    if not row["success_count"]:
        if row["error_count"]:
            return True, {"error": True}
        marker = non_terminal_eval_marker(row)
        return marker is not None, marker
    if kind == "PASS_FAIL":
        return True, {"pass": row["pass_count"], "fail": row["fail_count"]}
    if kind == "CHOICES":
        counts = {str(choice): 0 for choice in declared if choice not in (None, "")}
        for labels in _label_sets(row["str_lists"]):
            for label in sorted(labels):
                counts[label] = counts.get(label, 0) + 1
        return True, counts
    average = _score(row["avg_score"])
    return True, None if average is None else round(average * 100, 2)


def pivot_eval_counts(
    rows: Iterable[Mapping[str, Any]],
    *,
    output_types: Mapping[str, str | None],
    declared_choices: Mapping[str, Iterable[Any]],
) -> dict[Any, dict[str, Any]]:
    """``{trace, or (trace, span): {config: cell}}`` of an Observe list."""
    cells: dict[Any, dict[str, Any]] = {}
    for row in rows:
        config = str(row["eval_config_id"])
        held, cell = eval_count_cell(
            row, output_types.get(config), declared_choices.get(config, ())
        )
        if held:
            cells.setdefault(_cell_key(row), {})[config] = cell
    return cells


def _cell_key(row: Mapping[str, Any]) -> Any:
    if "observation_span_id" in row:
        return str(row["trace_id"]), str(row["observation_span_id"])
    return str(row["trace_id"])


def pivot_eval_scores(
    rows: Iterable[Mapping[str, Any]], *, output_types: Mapping[str, str | None]
) -> dict[Any, dict[str, Any]]:
    """``{trace, or (trace, span): {config: average}}`` of a prototype list. A
    trace's cell is ``{avg_score, pass_rate, count}`` or ``{per_choice}``; a
    span's is the number, or the ``{choice: %}`` itself."""
    cells: dict[Any, dict[str, Any]] = {}
    for row in rows:
        config = str(row["eval_config_id"])
        of_span = "observation_span_id" in row
        if not row["success_count"] and row["error_count"]:
            cells.setdefault(_cell_key(row), {})[config] = {"error": True}
            continue
        shares = per_choice_from_str_lists(row["str_lists"], output_types.get(config))
        average, rate = _score(row["avg_score"]), _score(row["pass_rate"])
        cell: Any
        if shares:
            cell = shares if of_span else {"per_choice": shares}
        elif average is None and rate is None:
            cell = non_terminal_eval_marker(row)
            if cell is None and not of_span:
                cell = {"avg_score": None, "pass_rate": None, "count": row["eval_count"]}
        elif of_span:
            cell = round(average * 100, 2) if average else round(rate or 0.0, 2)
        else:
            cell = {
                "avg_score": None if average is None else round(average * 100, 2),
                "pass_rate": None if rate is None else round(rate, 2),
                "count": row["eval_count"],
            }
        cells.setdefault(_cell_key(row), {})[config] = cell
    return cells


def pivot_span_annotations(
    rows: Iterable[Mapping[str, Any]], label_types: Mapping[str, str]
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """``{(project, trace, span): {label: answer}}``. A value that holds no
    answer adds nothing."""
    from tracer.services.score_analytics import list_cell

    cells: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        value = row["value"]
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                value = {}
        label = str(row["label_id"])
        answer = list_cell(value, str(label_types.get(label, "")).lower())
        if answer is not None:
            key = (
                str(row["tracer_project_id"]),
                str(row["trace_id"]),
                str(row["observation_span_id"]),
            )
            cells.setdefault(key, {})[label] = answer
    return cells


# -- one trace ------------------------------------------------------------------------------------

# Marks an exhausted iterator in the walks over a span tree. They keep a stack
# of child iterators, since a chain of parents may be deeper than the
# interpreter's recursion limit.
_EXHAUSTED = object()
# The keys of a span entry that are not a part attached to the span.
_ENTRY_TREE_KEYS = frozenset({"observation_span", "children", "_parent_id"})


class TraceDetail(TypedDict):
    """The body of the trace detail response."""

    trace: Row
    observation_spans: list[Row]
    summary: Row
    graph: Row
    capture_coverage: NotRequired[Row]
    issues: NotRequired[list[Row]]
    active_cluster_id: NotRequired[str | None]


def compute_trace_capture_coverage(spans_tree: list[Row]) -> Row | None:
    """``capture_coverage`` of a span tree."""
    pending = list(spans_tree)
    source_summary_present = False
    request_count = 0
    while pending:
        entry = pending.pop()
        span = entry.get("observation_span") or {}
        attrs = span.get("span_attributes") or {}
        nonadditive = attrs.get("fi.usage.contribution") == "none"
        source_summary_present |= nonadditive and attrs.get("fi.usage.scope") == "turn"
        request_count += not nonadditive and span.get("observation_type") == "llm"
        pending.extend(entry.get("children", []))
    return capture_coverage(
        source_summary_present=source_summary_present, request_count=request_count
    )


def _tree_spans(spans_tree: list[Row]) -> list[tuple[Row, Any]]:
    """Every span of a tree with the id of the span above it, in the order the
    page lists them. A span met again below itself raises ``RecursionError``."""
    found: list[tuple[Row, Any]] = []
    pending: list[tuple[Iterator[Row], Any, int | None]] = [
        (iter(spans_tree), None, None)
    ]
    open_entries: set[int] = set()
    while pending:
        entries, parent_id, owner = pending[-1]
        item = next(entries, _EXHAUSTED)
        if item is _EXHAUSTED:
            pending.pop()
            if owner is not None:
                open_entries.discard(owner)
            continue
        entry = cast("Row", item)
        if id(entry) in open_entries:
            raise RecursionError("span tree contains a cycle")
        span = entry.get("observation_span") or {}
        found.append((span, parent_id))
        children = entry.get("children", [])
        if children:
            open_entries.add(id(entry))
            pending.append((iter(children), span.get("id", ""), id(entry)))
    return found


def compute_trace_summary_and_graph(spans_tree: list[Row]) -> tuple[Row, Row]:
    """The totals and the agent graph the trace drawer shows of a span tree. A
    total cost is None when the price of a counted span is unknown."""
    found = _tree_spans(spans_tree)
    usage = []
    for span, parent_id in found:
        attrs = span.get("span_attributes") or {}
        usage.append(
            {
                "id": span.get("id"),
                "parent_span_id": parent_id or "",
                "name": span.get("name") or "",
                "kind": "LLM" if span.get("observation_type") == "llm" else "",
                "cost": span.get("cost"),
                "total_tokens": span.get("total_tokens") or 0,
                "prompt_tokens": span.get("prompt_tokens") or 0,
                "completion_tokens": span.get("completion_tokens") or 0,
                "operation": attrs.get("gen_ai.operation.name", ""),
                "contribution": attrs.get("fi.usage.contribution", ""),
                "usage_scope": attrs.get("fi.usage.scope", ""),
            }
        )
    counted, cost_unknown = billable_spans(usage)
    summary = {
        "total_spans": len(found),
        "total_duration_ms": max(
            (span.get("latency_ms") or 0 for span, parent in found if parent is None),
            default=0,
        ),
        "total_tokens": sum(row["total_tokens"] for row in counted),
        "total_prompt_tokens": sum(row["prompt_tokens"] for row in counted),
        "total_completion_tokens": sum(row["completion_tokens"] for row in counted),
        "total_cost": None
        if cost_unknown
        else math.fsum(row["cost"] or 0.0 for row in counted),
        "error_count": sum(span.get("status") == "ERROR" for span, _ in found),
        "span_type_counts": dict(
            Counter(span.get("observation_type", "unknown") for span, _ in found)
        ),
    }
    nodes = [
        {
            "id": span.get("id", ""),
            "name": span.get("name", ""),
            "type": span.get("observation_type", "unknown"),
            "latency_ms": span.get("latency_ms") or 0,
            "tokens": span.get("total_tokens") or 0,
            "status": span.get("status"),
        }
        for span, _ in found
    ]
    edges = [
        {"from": parent_id, "to": span.get("id", "")}
        for span, parent_id in found
        if parent_id
    ]
    return summary, {"nodes": nodes, "edges": edges}


def link_span_entries(
    span_map: dict[str, Row],
) -> tuple[list[Row], list[Row], set[str]]:
    """Link flat span entries into ``(roots, orphans, cut span ids)``.

    A span in a loop of parent links would hang under no root and drop out of
    the tree. One span of each loop is cut and listed with the orphans.
    """
    cuts = _loop_breaks({sid: entry["_parent_id"] for sid, entry in span_map.items()})
    roots: list[Row] = []
    orphans: list[Row] = []
    for sid, entry in span_map.items():
        parent_id = entry["_parent_id"]
        if parent_id is None:
            roots.append(entry)
        elif parent_id in span_map and sid not in cuts:
            span_map[parent_id]["children"].append(entry)
        else:
            orphans.append(entry)
    return roots, orphans, cuts


def trace_summary_from_span_dicts(spans: Sequence[Row]) -> Row | None:
    """The drawer's summary from flat span dicts, shaped as
    ``TrajectDbSpanReader.to_django_dict`` makes them. None when a span id
    appears twice: the tree would be a guess."""
    if len({span.get("id") for span in spans}) != len(spans):
        return None
    span_map = {
        span["id"]: {
            "observation_span": span,
            "children": [],
            "_parent_id": span.get("parent_span_id") or None,
        }
        for span in spans
    }
    roots, orphans, _ = link_span_entries(span_map)
    return compute_trace_summary_and_graph(roots + orphans)[0]


def _is_reported_count(value: Any) -> bool:
    """Whether ingest reads this as a token count: a finite number, or its text."""
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return False
    return isinstance(value, int | float) and math.isfinite(value)


def _span_total_tokens(row: Row, span_attrs: Row) -> Any:
    """The stored total, or None for a model call that reported no usage.

    The column has no null: a span sent without usage reads as a measured zero.
    Only the usage keys in its attributes tell them apart. A span whose usage
    was moved aside (``fi.usage.contribution`` = none) keeps its 0.
    """
    from tracer.utils.semantic_conventions import AttributeAliases

    total = row.get("total_tokens")
    if (
        total != 0
        or row.get("prompt_tokens")
        or row.get("completion_tokens")
        or str(row.get("observation_type") or "").lower() != "llm"
        or span_attrs.get("fi.usage.contribution") == "none"
    ):
        return total
    usage_keys = (
        *AttributeAliases.INPUT_TOKENS,
        *AttributeAliases.OUTPUT_TOKENS,
        *AttributeAliases.TOTAL_TOKENS,
        # The deprecated names the collector still accepts.
        "gen_ai.usage.prompt_tokens",
        "gen_ai.usage.completion_tokens",
    )
    if any(_is_reported_count(span_attrs.get(key)) for key in usage_keys):
        return total
    return None


def _json_value(value: Any, default: Any) -> Any:
    if not isinstance(value, str):
        return default if value is None else value
    try:
        return json.loads(value) if value else default
    except ValueError:
        return default


def _content_value(value: Any) -> Any:
    """An input or output: its JSON value, or the text itself."""
    return _json_value(value, {} if value is None else value)


def _span_entry(
    row: Row, project_id: str, eval_config_ids: set[str], tags: Any
) -> Row:
    """A stored span as an entry of the tree the trace page reads."""
    from tracer.constants.provider_logos import PROVIDER_LOGOS
    from tracer.utils.skill_files_read import nonspan_attributes, stored_events

    attrs = merge_span_attributes(
        row.get("attrs_string"),
        row.get("attrs_number"),
        row.get("attrs_bool"),
        row.get("span_attributes"),
    )
    provider = row.get("provider")
    parent_id = str(row["parent_span_id"]) if row.get("parent_span_id") else None
    config_id = str(row.get("custom_eval_config_id") or "")
    unpriced = (
        attrs.get("fi.cost.kind") == "unknown"
        and attrs.get("fi.usage.contribution") != "none"
    )
    span = {
        "id": str(row.get("id", "")),
        "project": project_id,
        "project_version": (
            str(row["project_version_id"]) if row.get("project_version_id") else None
        ),
        "trace": str(row.get("trace_id", "")),
        "parent_span_id": parent_id,
        "name": row.get("name"),
        "observation_type": row.get("observation_type"),
        "start_time": row.get("start_time"),
        "end_time": row.get("end_time"),
        "input": _content_value(row.get("input")),
        "output": _content_value(row.get("output")),
        "model": row.get("model"),
        "model_parameters": {},
        "latency_ms": row.get("latency_ms"),
        "org_id": None,
        "org_user_id": None,
        "prompt_tokens": row.get("prompt_tokens"),
        "completion_tokens": row.get("completion_tokens"),
        "total_tokens": _span_total_tokens(row, attrs),
        "response_time": None,
        "eval_id": None,
        "cost": None if unpriced else row.get("cost"),
        "status": row.get("status"),
        "status_message": row.get("status_message"),
        "tags": tags,
        "metadata": nonspan_attributes(row.get("metadata_json")),
        "span_events": stored_events(row.get("span_events")),
        "provider": provider,
        "provider_logo": PROVIDER_LOGOS.get(provider.lower()) if provider else None,
        "span_attributes": attrs,
        "custom_eval_config": config_id if config_id in eval_config_ids else None,
        "eval_status": None,
        "prompt_version": None,
    }
    return {"observation_span": span, "children": [], "_parent_id": parent_id}


def _eval_config_info(config: Any) -> Row:
    """What the page shows of an eval config. The name its user gave comes before
    the template's, as in the column headers of the trace list."""
    from model_hub.utils.eval_list import derive_output_type

    template = config.eval_template
    if not template:
        return {
            "name": config.name or str(config.id),
            "output_type": None,
            "template_type": None,
            "choices": [],
            "choices_map": {},
        }
    return {
        "name": config.name or template.name,
        "output_type": derive_output_type(template),
        "template_type": getattr(template, "template_type", None),
        "choices": list(getattr(template, "choices", None) or []),
        "choices_map": dict(
            getattr(template, "config", {}).get("choices_map", {}) or {}
        ),
    }


def _option_list(raw: Any) -> list[str]:
    value = _json_value(raw, []) if isinstance(raw, str) else raw
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if item not in (None, "")]


def _eval_score_entry(row: Row, info: Row) -> Row:
    """One eval of a span as the drawer reads it. An eval that failed or has not
    finished has no score, whatever its columns hold."""
    from agentic_eval.core_evals.fi_utils.code_sandbox_cause import (
        code_sandbox_error_code,
    )
    from tracer.utils.helper import _normalize_eval_output_type

    number, passed = row.get("output_float"), row.get("output_bool")
    text, options = row.get("output_str"), _option_list(row.get("output_str_list"))
    pass_fail = _normalize_eval_output_type(info["output_type"]) == "PASS_FAIL"
    status = (row.get("status") or "").lower()
    skipped_reason = row.get("skipped_reason")
    explanation = row.get("eval_explanation", "")
    errored = bool(row.get("error")) or text == "ERROR" or status == "errored"

    score: float | None = None
    result: Any = None
    if errored or status in _UNFINISHED:
        options = []
    else:
        if options:
            result = options
        elif pass_fail and passed is not None:
            score, result = 100 if passed else 0, bool(passed)
        elif number is not None:
            score = round(number * 100, 2)
        elif passed is not None:
            score = 100 if passed else 0
        if text and not options:
            result = text
    message = (row.get("error_message") or None) if errored else None
    return {
        "eval_config_id": str(row["eval_config_id"]),
        "eval_name": info["name"],
        "output_type": info["output_type"],
        "template_type": info["template_type"],
        "score": score,
        "score_label": ", ".join(options) or None,
        "score_items": options or None,
        "result": result,
        "explanation": explanation
        or (skipped_reason if status == "skipped" else None)
        or None,
        "status": status or None,
        "error": errored,
        "error_code": (
            code_sandbox_error_code(message) or code_sandbox_error_code(explanation)
            if errored
            else None
        ),
        "error_message": message,
        "skipped": status == "skipped",
        "skipped_reason": skipped_reason,
        "target_type": row.get("target_type"),
    }


def _attach_evals(
    span_map: dict[str, Row],
    rows: Iterable[Row],
    configs: Mapping[str, Row],
    *,
    root_span_id: str | None,
    unavailable: bool,
) -> None:
    """Give each entry its ``eval_scores`` and its ``eval_rollup``."""
    from tracer.services.eval_tiles import build_eval_rollup, latest_row_per_eval

    held = []
    for row in rows:
        span_id = str(row.get("span_id") or "")
        if span_id in span_map and str(row.get("eval_config_id") or "") in configs:
            name = span_map[span_id]["observation_span"].get("name") or span_id
            held.append({**row, "span_id": span_id, "span_name": name})
    for entry in span_map.values():
        entry["eval_scores"] = []
    for row in latest_row_per_eval(held):
        info = configs[str(row["eval_config_id"])]
        span_map[row["span_id"]]["eval_scores"].append(_eval_score_entry(row, info))
    rollups = {} if unavailable else build_eval_rollup(held, configs, root_span_id)
    for span_id, entry in span_map.items():
        empty: Row = {
            "scope": "trace" if span_id == root_span_id else "span",
            "evals": [],
        }
        if unavailable:
            empty["error"] = True
        entry["eval_rollup"] = rollups.get(span_id, empty)


def _attach_annotations(
    span_map: dict[str, Row], rows: Sequence[Row], *, unavailable: bool
) -> None:
    from model_hub.models.develop_annotations import AnnotationsLabels

    label_ids = {str(row["label_id"]) for row in rows if row.get("label_id")}
    labels = (
        {str(x.id): x for x in AnnotationsLabels.objects.filter(id__in=label_ids)}
        if label_ids
        else {}
    )
    for entry in span_map.values():
        entry["annotations"] = []
        if unavailable:
            entry["annotation_unavailable"] = True
    for row in rows:
        entry = span_map.get(str(row.get("span_id") or ""))
        if entry is None:
            continue
        label_id = str(row.get("label_id") or "")
        label = labels.get(label_id)
        entry["annotations"].append(
            {
                "label_id": label_id or None,
                "label_name": getattr(label, "name", None),
                "label_type": getattr(label, "type", None),
                "value": _json_value(row.get("value"), {}),
            }
        )


def _names_a_provider_call_id(
    span_attributes: list[Any], span_metadata: list[Any]
) -> bool:
    """Whether a span, or the trace's Postgres row, names a provider call id."""
    from tracer.services.simulation_recordings import span_call_links

    for attributes, metadata in zip(span_attributes, span_metadata, strict=True):
        _, provider_call_id = span_call_links(attributes, metadata=metadata)
        if provider_call_id is not None and str(provider_call_id).strip():
            return True
    return False


def _withhold_trace_recordings(
    request: Any,
    span_map: dict[str, Row],
    trace_data: Row | None,
    *,
    resource_json_by_span: Mapping[str, str],
    project_id: str,
    trace_id: str,
    read_deadline: ReadDeadline,
    unserved_rows: bool,
    test_execution_id: Any = None,
    call_execution_id: Any = None,
    header_tags: list[Any] | None = None,
) -> tuple[Row | None, bool]:
    """Serve the trace without recordings where its simulation run keeps none.

    Ingestion marks only the span of the pulled call. So where any span, or the
    trace's Postgres row, is linked to a call whose run keeps no recordings,
    every span is served without them: the span, its evals, its annotations and
    its rollup. A recording's URL is left out wherever it stands, cut out of the
    text that quotes it, and every other URL with it.

    What the spans named before they were replaced counts too, and what a live
    span that is not served names (``read_detail_trace_evidence``). A run or
    call the request names can only withhold more. Where the organization is
    unknown, a trace that names a provider call id, or has any such evidence, is
    withheld: the call cannot be looked up.

    Changes the entries and ``header_tags`` in place. Returns the trace header
    as served, and whether the trace is withheld. A lookup that fails raises:
    the trace is not served then.
    """
    from simulate.utils.recording_visibility import (
        execution_recordings_kept,
        recording_urls_in,
        withhold_every_url,
        withhold_span_payload,
    )
    from tracer.services import simulation_recordings
    from tracer.services.simulation_recordings import (
        PageRecordingGate,
        recording_lookups,
        request_organization,
        withhold_trace_spans,
    )

    organization = request_organization(request)
    entries = list(span_map.values())
    spans = [entry["observation_span"] for entry in entries]
    span_attributes = [span.get("span_attributes") for span in spans]
    span_metadata = [span.get("metadata") for span in spans]
    span_resources = [resource_json_by_span.get(str(span.get("id"))) for span in spans]
    if trace_data is not None:
        # The Postgres row's metadata may link the call too: one more row, with
        # no attributes.
        span_attributes.append({})
        span_metadata.append(trace_data.get("metadata"))
        span_resources.append(None)
    evidence = simulation_recordings.read_detail_trace_evidence(
        project_id, trace_id, unserved_rows=unserved_rows, deadline=read_deadline
    )
    gate = PageRecordingGate(
        organization,
        span_attributes,
        extra_call_ids=(call_execution_id,),
        span_metadata=span_metadata,
        span_resources=span_resources,
        span_evidence=evidence.elements,
    )
    with recording_lookups():
        named_run_kept = execution_recordings_kept(test_execution_id, organization)
    strict_mode = evidence.strict or (
        organization is None
        and (
            bool(evidence.elements)
            or _names_a_provider_call_id(span_attributes, span_metadata)
        )
    )
    if named_run_kept and not gate.withholds_any and not strict_mode:
        return trace_data, False

    parts = [
        {key: value for key, value in entry.items() if key not in _ENTRY_TREE_KEYS}
        for entry in entries
    ]
    urls = withhold_trace_spans([*spans, *parts], gate.call_urls(), every_url=True)
    for entry, served in zip(entries, parts, strict=True):
        for key, value in served.items():
            entry[key] = without_quoted_recordings(value, urls)
    if trace_data is None:
        # The header is built from the root span, served without them already.
        # Its tags are read apart from the span, so they are cleaned here.
        if header_tags is not None:
            payload: Row = {"tags": list(header_tags)}
            withhold_span_payload(payload, urls=urls | recording_urls_in(payload))
            withhold_every_url(payload)
            header_tags[:] = payload["tags"]
        return None, True
    trace_data = dict(trace_data)
    withhold_span_payload(trace_data, urls=urls | recording_urls_in(trace_data))
    withhold_every_url(trace_data)
    return trace_data, True


def _detail_project_ids(
    request: Any,
    project_id: str | None,
    test_execution_id: Any,
    call_execution_id: Any,
    scope_project_ids: Sequence[str] | None,
) -> tuple[list[str], bool]:
    """The projects a trace may be read from, and whether a run the caller can
    read chose them. One more than the read takes, so that it refuses."""
    from tracer.models.project import Project
    from tracer.services.simulation_project import (
        run_read_denied,
        run_scope_project_ids,
        simulation_scope_for_run,
    )
    from tracer.views.trace import _project_workspace_scope_q

    if test_execution_id is not None or call_execution_id is not None:
        run: Row = {
            "test_execution_id": test_execution_id,
            "call_execution_id": call_execution_id,
        }
        scope = simulation_scope_for_run(request, **run)
        if scope is not None:
            return run_scope_project_ids(scope, project_id), True
        if run_read_denied(request, **run):
            # It reads as a missing trace, never from the caller's own projects.
            return [], False
    if scope_project_ids is not None:
        return [
            str(value)
            for value in scope_project_ids
            if not project_id or str(value) == str(project_id)
        ][: MAX_ACCESSIBLE_PROJECTS + 1], False
    manager = getattr(Project, "no_workspace_objects", Project.objects)
    projects = manager.filter(_project_workspace_scope_q(request, project_prefix=""))
    if project_id:
        projects = projects.filter(id=project_id)
    ids = projects.values_list("id", flat=True)[: MAX_ACCESSIBLE_PROJECTS + 1]
    return [str(value) for value in ids], False


def _organization_label_ids(organization_id: Any) -> tuple[str, ...] | None:
    """The labels whose scores a trace of this organization shows, None for all.

    By organization only: a score on a label of another workspace, or on a
    deleted one, is still shown, without its name.
    """
    from model_hub.models.develop_annotations import AnnotationsLabels

    ids = list(
        AnnotationsLabels._base_manager.filter(
            organization_id=organization_id
        ).values_list("id", flat=True)[: MAX_TRACE_DETAIL_ANNOTATION_LABELS + 1]
    )
    if len(ids) > MAX_TRACE_DETAIL_ANNOTATION_LABELS:
        return None
    return tuple(str(value) for value in ids if value)


def _postgres_trace(view: Any, trace_id: str, project_id: str) -> Row | None:
    """The trace's Postgres row as the serializer shows it. A trace the
    collector wrote has none."""
    from django.db.utils import ProgrammingError

    from tracer.models.trace import Trace

    try:
        trace = Trace.objects.filter(id=trace_id, project_id=project_id).first()
    except ProgrammingError:
        return None  # An installation without the table.
    return view.get_serializer(trace).data if trace is not None else None


def _header_of_root(
    trace_id: str,
    project_id: str,
    root: Row,
    rows: Sequence[Row],
    summary: Row,
    tags: list[Any],
) -> Row:
    """The header of a trace with no Postgres row, from its root span."""
    # The root's session comes first, then that of the first span with one.
    ordered = [row for row in rows if not row.get("parent_span_id")] + list(rows)
    sessions = (str(row.get("trace_session_id") or "") for row in ordered)
    return {
        "id": str(trace_id),
        "project": str(project_id),
        "project_version": root.get("project_version"),
        "name": root.get("name"),
        "metadata": root.get("metadata") or {},
        "input": root.get("input"),
        "output": root.get("output"),
        "error": summary["error_count"] > 0,
        "session": next((sid for sid in sessions if sid and sid != NIL_UUID), None),
        "external_id": None,
        "tags": tags,
    }


def _add_error_feed(
    result: TraceDetail,
    request: Any,
    *,
    project_id: str,
    trace_id: str,
    cluster_id: str | None,
    restrict_to_cluster: bool,
    strict_mode: bool,
) -> None:
    """Add the trace's Error Feed issues. They are an extra: a failed read
    leaves the trace without them."""
    from django.db import DatabaseError

    try:
        from tracer.queries.trace_error_feed import (
            annotate_trace_detail_with_error_feed,
            is_error_feed_entitled,
        )

        organization = getattr(request, "organization", None)
        if not is_error_feed_entitled(
            organization_id=getattr(organization, "id", None)
        ):
            return
        # An issue quotes the trace, so it is served as strictly as the trace.
        issues, active_cluster_id = annotate_trace_detail_with_error_feed(
            project_id=str(project_id),
            trace_id=str(trace_id),
            observation_spans=result["observation_spans"],
            cluster_id=cluster_id or None,
            restrict_to_cluster=restrict_to_cluster,
            strict_mode=strict_mode,
        )
        if issues:
            result["issues"] = issues
            if active_cluster_id:
                result["active_cluster_id"] = active_cluster_id
    except (DatabaseError, LookupError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning(
            "trace_detail_error_feed_enrichment_failed",
            trace_id=str(trace_id),
            project_id=str(project_id),
            error=str(exc),
        )


def retrieve_trace_detail(
    view: Any,
    request: Any,
    trace_id: str,
    analytics: TrajectDbQueryService | None = None,
    *,
    project_id: str | None = None,
    test_execution_id: Any = None,
    call_execution_id: Any = None,
    cluster_id: str | None = None,
    restrict_to_cluster: bool = False,
    scope_project_ids: Sequence[str] | None = None,
) -> TraceDetail:
    """The trace page's response for one trace.

    The caller's projects are resolved in Postgres first, and only those are
    searched. ``project_id`` pins the read to the project the trace was opened
    from. With a run the caller can read, the hidden project of its agent
    replaces the caller's projects; ``scope_project_ids``, a shared link's
    projects, replaces them too.

    Raises ``Trace.DoesNotExist`` for a trace none of them holds, with
    ``scope_searched`` or ``scope_empty`` for the log only: whether another
    project holds it is not told. ``TraceDetailReadUnavailable`` and
    ``RecordingLookupUnavailable`` mean that the trace could not be read whole.
    """
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.trace import Trace
    from tracer.models.why import NOT_A_RESCORE_COPY

    project_ids, run_scoped = _detail_project_ids(
        request, project_id, test_execution_id, call_execution_id, scope_project_ids
    )
    # The eval table has no project column: only configs of the project that
    # holds the trace are read, and only those label a row.
    configs: Row = {}

    def eval_config_ids(selected_project_id: str) -> tuple[str, ...]:
        found = CustomEvalConfig.objects.filter(
            NOT_A_RESCORE_COPY, project_id=selected_project_id, deleted=False
        ).select_related("eval_template")[: MAX_TRACE_DETAIL_EVAL_CONFIGS + 1]
        configs.update({str(config.id): config for config in found})
        return tuple(configs)

    organization_id = getattr(getattr(request, "organization", None), "id", None)
    if run_scoped or scope_project_ids is not None:
        organization_id = None
    label_ids: Row = {}
    if isinstance(organization_id, str | UUID) and str(organization_id):
        label_ids["annotation_label_ids_resolver"] = lambda _project_id: (
            _organization_label_ids(organization_id)
        )

    deadline = ReadDeadline.start(TRACE_DETAIL_DEADLINE_MS)
    pinned = bool(project_id)
    try:
        read = read_trace_detail(
            analytics=analytics,
            project_ids=project_ids,
            trace_id=str(trace_id),
            eval_config_ids_resolver=eval_config_ids,
            unstamped_scores_resolver=lambda held: unstamped_score_scope([held]),
            **label_ids,
        )
    except TraceDetailNotFound:
        raise Trace.DoesNotExist(
            "scope_searched" if any(project_ids) else "scope_empty"
        ) from None
    logger.info(
        "trace_detail_read_completed",
        query_count=read.query_count,
        elapsed_ms=round(read.elapsed_ms, 2),
        span_count=len(read.spans),
        authorized_project_count=len(project_ids),
        project_pinned=pinned,
        has_unserved_span_rows=read.has_unserved_span_rows,
    )
    project_id = read.project_id
    trace_data = _postgres_trace(view, trace_id, project_id)

    # Tags edited in the app replace the ones that came with the trace. A list
    # saved empty shows no tags.
    trace_tags = read_saved_tags(
        analytics=analytics,
        project_id=project_id,
        entity_type=ENTITY_TRACE,
        entity_ids=[str(trace_id)],
    ).get(str(trace_id))
    span_tags = read_saved_tags(
        analytics=analytics,
        project_id=project_id,
        entity_type=ENTITY_SPAN,
        entity_ids=[str(row["id"]) for row in read.spans],
    )
    ingested_tags = {
        str(row["id"]): _json_value(row.get("tags"), []) for row in read.spans
    }
    if trace_data is not None and trace_tags is not None:
        trace_data["tags"] = trace_tags

    config_ids = set(read.eval_config_ids)
    span_map = {
        str(row["id"]): _span_entry(
            row,
            project_id,
            config_ids,
            span_tags.get(str(row["id"]), ingested_tags[str(row["id"])]),
        )
        for row in read.spans
    }
    roots, orphans, cuts = link_span_entries(span_map)
    if cuts:
        logger.warning("trace_detail_parent_loop", cut_spans=len(cuts))
    root_id = str(roots[0]["observation_span"]["id"]) if roots else None
    _attach_evals(
        span_map,
        read.evals,
        {
            config_id: _eval_config_info(config)
            for config_id, config in configs.items()
            if config_id in config_ids
        },
        root_span_id=root_id,
        unavailable=read.eval_unavailable,
    )
    _attach_annotations(
        span_map, read.annotations, unavailable=read.annotation_unavailable
    )

    # Once every part is attached, so that none serves a recording its span is
    # served without. Without a Postgres row the header shows the trace's saved
    # tags, else those the root span came with, never the root's saved ones.
    header_tags: list[Any] | None = None
    if trace_data is None:
        header_tags = list(
            trace_tags
            if trace_tags is not None
            else parse_ingested_tags(ingested_tags.get(root_id or ""))
        )
    trace_data, withheld = _withhold_trace_recordings(
        request,
        span_map,
        trace_data,
        resource_json_by_span=read.resource_json_by_span,
        project_id=project_id,
        trace_id=str(trace_id),
        read_deadline=deadline,
        unserved_rows=read.has_unserved_span_rows,
        test_execution_id=test_execution_id,
        call_execution_id=call_execution_id,
        header_tags=header_tags,
    )
    for entry in span_map.values():
        del entry["_parent_id"]

    tree = roots + orphans
    summary, graph = compute_trace_summary_and_graph(tree)
    if trace_data is None:
        root = roots[0]["observation_span"] if roots else {}
        trace_data = _header_of_root(
            trace_id, project_id, root, read.spans, summary, header_tags or []
        )
    result: TraceDetail = {
        "trace": trace_data,
        "observation_spans": tree,
        "summary": summary,
        "graph": graph,
    }
    coverage = compute_trace_capture_coverage(tree)
    if coverage is not None:
        result["capture_coverage"] = coverage
    if not run_scoped:
        _add_error_feed(
            result,
            request,
            project_id=project_id,
            trace_id=str(trace_id),
            cluster_id=cluster_id,
            restrict_to_cluster=restrict_to_cluster,
            strict_mode=withheld,
        )
    return result


__all__ = [
    "EvalFilterMetadata",
    "NON_TERMINAL_STATUS_RANK",
    "ObserveTraceViewListBuilder",
    "PageContentIncomplete",
    "PageIdentity",
    "ResultLimitExceeded",
    "SKILL_SPLIT_METRICS",
    "SpanTraceMapIntegrityError",
    "SpanViewListBuilder",
    "TRACE_SIMULATION_EXCLUSION_FILTER",
    "TRACE_SIMULATION_ONLY_FILTER",
    "TraceDetail",
    "TraceViewListBuilder",
    "TraceViewQueryService",
    "USAGE_COLUMNS",
    "UnstampedScores",
    "UnsupportedFilterShapeError",
    "VOICE_CALL_ROOT_FILTER",
    "VOICE_CALL_SIMULATOR_EXCLUSION_FILTER",
    "VOICE_CALL_SIMULATOR_ONLY_FILTER",
    "ViewQueryResult",
    "VoiceViewListBuilder",
    "apply_trace_rollup",
    "capture_coverage",
    "choice_labels",
    "compute_trace_capture_coverage",
    "compute_trace_summary_and_graph",
    "is_native_session_id_filter",
    "link_span_entries",
    "non_terminal_eval_marker",
    "parse_session_id_uuid",
    "per_choice_from_str_lists",
    "pivot_eval_counts",
    "pivot_eval_scores",
    "pivot_span_annotations",
    "read_attribute_values",
    "read_page_content",
    "read_page_evals",
    "read_sorted_page",
    "read_span_annotations",
    "read_trace_page_content",
    "read_trace_rollups",
    "read_trace_tags",
    "read_trace_users",
    "reads_choice_lists",
    "resolve_eval_filter_metadata",
    "retrieve_trace_detail",
    "trace_summary_from_span_dicts",
    "unstamped_score_scope",
    "usage_column",
    "view_cursor_supported",
]
