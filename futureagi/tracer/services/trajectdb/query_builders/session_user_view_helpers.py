"""The statements of the session and user pages, over TrajectDB.

One page is one statement: ``spans`` is grouped by the session (or the user)
and the trace, merged ids become one, every filter is applied, and the rows
come back in page order with the exact number of rows that match. A cursor is
the ``(time, id)`` of the last row in whole microseconds, and the order is
computed in the same unit, so no row is skipped or repeated between pages.

What a filter means:

* Sessions: a leaf holds when any span (any result, any annotation) of the
  session satisfies it, also a negated one: ``is not A`` finds a session with
  something that is not A. A span without a model (status, ...) is not A
  either, and is empty. A custom attribute is empty when no span has it, and an
  eval or an annotation when a trace has none.
* A trace name is the sender's, or else the name of the trace's root.
* Users: a negated attribute, eval or annotation leaf needs the value to be
  present and none of the user's to match. A negated span dimension
  (``status``, ``model``, ...) holds when any span satisfies it.

What keeps the reads fast (TrajectDB 1.14.2 reads each span whole otherwise,
2 to 4 s instead of 0.03 s for 72,000 spans):

* ``spans`` has no alias, ``is_deleted = 0`` is bare, and nothing is joined to
  it before it is grouped.
* Each leaf is a grouped read of its own with the condition in WHERE.
  ``maxIf``, ``lower(attribute)`` and ``NOT (attribute ILIKE ...)`` leave the
  fast path, so a negation compares two counts instead.
* ``parent_span_id``, inputs and outputs are read for the rows of a page only,
  or when a filter or a sort needs them. A latency reads the roots by their
  mark (``filters.root_arms``).

Every value and every attribute name is bound. Nothing a caller sends is ever
written into a statement.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final, NamedTuple

from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.params import text_literal
from tracer.services.trajectdb.query_builders.dashboard_base import (
    GRANULARITIES,
    bucket_sql,
)
from tracer.services.trajectdb.query_builders.filters import (
    ROOT_MARK_SQL,
    FilterTranslationError,
    TrajectDbFilterCompiler,
    is_large_number,
    large_number_sql,
    normalize_filter_op,
    root_arms,
)
from tracer.services.trajectdb.query_builders.why_events import (
    EVAL_COMPLETED_PREDICATE,
    EVAL_LIVE_PREDICATE,
    EVAL_TABLE,
    _eval_time_sql,
)
from tracer.services.trajectdb.span_reader import (
    NIL_UUID,
    ROOT_SQL,
    SESSION_REMAP,
    USER_REMAP,
    TrajectDbSpanReader,
    merge_span_attributes,
    to_ns,
    typed_attributes,
)
from tracer.services.trajectdb.writers.adapter import _is_overflow_key

ANNOTATION_TABLE: Final = "pg_model_hub_score"
UnsupportedFilterShapeError = FilterTranslationError

DEFAULT_LOOKBACK: Final = timedelta(days=30)
MAX_PAGE_IDS: Final = 1_000
# The names of failed tools a trace row of the session page carries.
FAILED_TOOL_NAMES: Final = 3
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SUMMARY_NAME: Final = "pydantic_ai.agent.run"

SESSION_ID_COLUMNS = frozenset({"session", "session_id", "trace_session_id"})
END_USER_COLUMNS = frozenset({"end_user_id", "user"})
_TIME_COLUMNS = frozenset({"created_at", "start_time"})
_RELATION_TYPES = frozenset({"EVAL_METRIC", "ANNOTATION"})
_NON_NATIVE_TYPES = _RELATION_TYPES | {"SPAN_ATTRIBUTE", "SKILL"}
_ANNOTATION_COLUMNS = frozenset({"annotator", "has_annotation", "my_annotations"})
_NEGATED = {
    "not_equals": "equals",
    "not_in": "in",
    "not_contains": "contains",
    "not_between": "between",
}
_COMPARE = {
    "equals": "=",
    "greater_than": ">",
    "greater_than_or_equal": ">=",
    "less_than": "<",
    "less_than_or_equal": "<=",
}
_TEXT_TYPES = frozenset({"", "text", "string", "categorical"})
_NUMBER_TYPES = frozenset({"number", "numeric", "float", "integer"})
_BOOLEAN_TYPES = frozenset({"boolean", "bool"})
# ``toTypeName`` of an attribute, by the type a picked value names, as in
# ``trace_view_helpers``. The server gives a whole number the smallest type that
# holds it, also when ``3.0`` was sent.
_STORED_TYPES = {
    "text": "('String')",
    "number": (
        "('Float32', 'Float64', 'Int8', 'Int16', 'Int32', 'Int64', "
        "'UInt8', 'UInt16', 'UInt32', 'UInt64')"
    ),
    "boolean": "('Bool')",
}
_JSON_STORED_TYPES = {
    "text": "('String')",
    "number": "('Int64', 'UInt64', 'Double')",
    "boolean": "('Bool')",
}
_NUMBER_TEXT = re.compile(r"[-+0-9.e]*", re.IGNORECASE)

# Span dimensions a filter names -> how they are read on the fast path.
SPAN_DIMENSIONS: dict[str, str] = {
    "status": "status",
    "model": "model",
    "provider": "provider",
    "observation_type": "attributes['observation_type']",
    "span_kind": "attributes['observation_type']",
    "node_type": "attributes['observation_type']",
    "name": "name",
    "span_name": "name",
    "trace_name": "attributes['trace_name']",
}
# A root whose sender named no trace: its own name is the trace's, as in the
# trace list. The collector's spans never carry a trace name.
_UNNAMED_ROOT: Final = (
    "(attributes['trace_name'] IS NULL OR attributes['trace_name'] = '') "
    f"AND {ROOT_SQL}"
)


class Statement(NamedTuple):
    sql: str
    params: dict[str, Any]


class _TypedTest(NamedTuple):
    """A test of an attribute that also asks which type it is stored as. The
    server compares across types (``7``, ``"7"`` and ``"007"`` are equal), and
    ``toTypeName`` leaves the fast path, so the spans the cheap ``where`` leaves
    are tested again with ``exact``, over ``value`` as ``held``."""

    where: str
    value: str
    exact: str


class UnsupportedBoundedUserListQuery(ValueError):
    """A Users page was asked for an order or a filter it has no column for."""


# -- filters as the frontend sends them --------------------------------------------


def filter_column(item: Mapping[str, Any]) -> str:
    return str(item.get("column_id") or item.get("columnId") or "")


def filter_config(item: Mapping[str, Any]) -> dict[str, Any]:
    config = item.get("filter_config") or item.get("filterConfig") or {}
    return config if isinstance(config, dict) else {}


def filter_col_type(item: Mapping[str, Any]) -> str:
    config = filter_config(item)
    return str(
        config.get("col_type")
        or config.get("colType")
        or item.get("col_type")
        or item.get("colType")
        or ""
    ).upper()


def _filter_type(config: Mapping[str, Any]) -> str:
    return str(config.get("filter_type") or config.get("filterType") or "").lower()


def _filter_op(config: Mapping[str, Any]) -> str:
    raw = config.get("filter_op") or config.get("filterOp") or "equals"
    return normalize_filter_op(str(raw)) or "equals"


def _filter_value(config: Mapping[str, Any]) -> Any:
    return config.get("filter_value", config.get("filterValue"))


def _as_list(value: Any) -> list[Any]:
    values = list(value) if isinstance(value, (list, tuple, set)) else [value]
    return [item for item in values if item is not None and item != ""]


def _choices(raw: Any) -> list[str]:
    """The categories or annotators of a filter, every one checked as sent."""
    from tracer.utils.score_filter import checked_choices

    try:
        return checked_choices(raw)
    except ValueError as exc:
        raise UnsupportedFilterShapeError(str(exc)) from exc


def _annotators(raw: Any) -> list[str]:
    """The annotator UUIDs of a filter, every one checked and canonicalized."""
    from tracer.utils.score_filter import checked_annotators

    try:
        return checked_annotators(raw)
    except ValueError as exc:
        raise UnsupportedFilterShapeError(str(exc)) from exc


def _range(value: Any) -> tuple[Any, Any]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise UnsupportedFilterShapeError("a range needs two values")
    return value[0], value[1]


def is_time_filter(item: Mapping[str, Any]) -> bool:
    return (
        filter_column(item) in _TIME_COLUMNS
        and filter_col_type(item) not in _NON_NATIVE_TYPES
    )


def parse_time(value: Any) -> datetime:
    """An aware UTC time; a naive one is UTC."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise UnsupportedFilterShapeError("unreadable time in a filter") from exc
    elif isinstance(value, date) and not isinstance(value, datetime):
        value = datetime(value.year, value.month, value.day)
    if not isinstance(value, datetime):
        raise UnsupportedFilterShapeError("a time filter needs a time")
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


_MICROSECOND = timedelta(microseconds=1)


@dataclass(frozen=True)
class RequestWindow:
    """``[start, end)`` and what a complement filter cuts out of it."""

    start: datetime
    end: datetime
    excluded: tuple[tuple[datetime, datetime], ...] = ()

    @property
    def empty(self) -> bool:
        return self.start >= self.end or any(
            low <= self.start and self.end <= high for low, high in self.excluded
        )

    @classmethod
    def of(
        cls, filters: Iterable[Mapping[str, Any]], *, now: datetime | None = None
    ) -> RequestWindow:
        """The intersection of every time filter. An open start is
        ``DEFAULT_LOOKBACK`` ago and an open end is now."""
        now = now or datetime.now(UTC)
        starts: list[datetime] = []
        ends: list[datetime] = []
        excluded: list[tuple[datetime, datetime]] = []
        nothing = False
        for item in filters:
            if not isinstance(item, Mapping) or not is_time_filter(item):
                continue
            config = filter_config(item)
            op, value = _filter_op(config), _filter_value(config)
            if op == "is_null":
                nothing = True  # every span has a start
            elif op == "is_not_null":
                continue
            elif op in {"between", "not_between"}:
                low, high = map(parse_time, _range(value))
                if op == "between":
                    starts.append(low)
                    ends.append(high)
                else:
                    excluded.append((low, high))
            elif op == "equals":
                starts.append(parse_time(value))
                ends.append(parse_time(value) + _MICROSECOND)
            elif op == "not_equals":
                excluded.append((parse_time(value), parse_time(value) + _MICROSECOND))
            elif op == "greater_than":
                starts.append(parse_time(value) + _MICROSECOND)
            elif op == "greater_than_or_equal":
                starts.append(parse_time(value))
            elif op == "less_than":
                ends.append(parse_time(value))
            elif op == "less_than_or_equal":
                ends.append(parse_time(value) + _MICROSECOND)
            else:
                raise UnsupportedFilterShapeError("unsupported time operator")
        start = max(starts) if starts else now - DEFAULT_LOOKBACK
        end = min(ends) if ends else now
        if nothing:
            end = start
        return cls(start, end, tuple(excluded))


# -- running a statement -------------------------------------------------------------


def from_us(value: Any) -> datetime | None:
    """Epoch microseconds as an aware time, None for none."""
    if value is None:
        return None
    return _EPOCH + timedelta(microseconds=int(value))


def _ns_to_us(expression: str) -> str:
    """Whole epoch microseconds from an Int64 nanosecond expression without
    Float64 rounding (TrajectDB 1.14.8 ``intDiv`` loses 1 us above 2^53)."""
    return f"toUnixTimestamp64Micro(fromUnixTimestamp64Nano({expression}))"


def read_rows(
    service: Any,
    statement: Statement,
    *,
    deadline: ReadDeadline | None = None,
    cap_ms: int | None = None,
) -> list[dict[str, Any]]:
    """The rows of one statement, stopped at ``cap_ms`` or at what is left of
    ``deadline``, whichever is less. A column ``<name>_us`` comes back as the
    aware time ``<name>``."""
    if deadline is not None:
        cap_ms = deadline.remaining_ms(cap_ms)
    result = service.execute(statement.sql, statement.params, timeout_ms=cap_ms)
    rows = result.as_dicts()
    times = [column for column in result.columns if column.endswith("_us")]
    for row in rows:
        for column in times:
            row[column[:-3]] = from_us(row.pop(column))
    return rows


# -- the parts every statement is made of -----------------------------------------------


class _Bound:
    """Parameters of one statement. ``value`` binds and returns a placeholder."""

    def __init__(self) -> None:
        self.params: dict[str, Any] = {}

    def value(self, value: Any, kind: str | None = None) -> str:
        if kind is None:
            if isinstance(value, bool):
                kind = "Bool"
            elif isinstance(value, int):
                kind = "Int64"
            elif isinstance(value, float):
                kind = "Float64"
            else:
                kind, value = "String", str(value)
        name = f"v{len(self.params)}"
        self.params[name] = value
        return f"{{{name}:{kind}}}"

    def texts(self, values: Iterable[Any]) -> str:
        return self.value([str(value) for value in values], "Array(String)")


def _number(value: Any) -> float:
    if isinstance(value, bool):
        raise UnsupportedFilterShapeError("a number filter needs a number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise UnsupportedFilterShapeError("a number filter needs a number") from exc
    if not math.isfinite(number):
        raise UnsupportedFilterShapeError("a number filter needs a finite number")
    return number


def _boolean(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"true", "1"}:
        return True
    if text in {"false", "0"}:
        return False
    raise UnsupportedFilterShapeError("a boolean filter needs true or false")


def like_pattern(op: str, value: Any) -> str:
    """The ILIKE pattern of a literal text; its own ``%`` and ``_`` are plain."""
    text = str(value)
    for special in ("\\", "%", "_"):
        text = text.replace(special, "\\" + special)
    before = "%" if op in {"contains", "ends_with"} else ""
    after = "%" if op in {"contains", "starts_with"} else ""
    return f"{before}{text}{after}"


def _text_match(bound: _Bound, expression: str, op: str, value: Any) -> str:
    """A positive text comparison; upper and lower case are the same. An empty
    value is no value here; ``_answer_match`` refuses it instead."""
    return _texts_match(bound, expression, op, _as_list(value))


def _texts_match(
    bound: _Bound, expression: str, op: str, values: Sequence[Any]
) -> str:
    if op not in {"equals", "in", "contains", "starts_with", "ends_with"}:
        raise UnsupportedFilterShapeError("unsupported text operator")
    return _any_of(
        [f"{expression} ILIKE {bound.value(like_pattern(op, one))}" for one in values]
    )


def _stored_kind(name: str) -> str:
    """The key of ``_STORED_TYPES`` for the type a picked value names."""
    if name in _NUMBER_TYPES | {"double", "unsigned_integer"}:
        return "number"
    if name in _BOOLEAN_TYPES:
        return "boolean"
    if name in _TEXT_TYPES:
        return "text"
    raise UnsupportedFilterShapeError("unsupported attribute type")


def _in_a_scalar(text: str) -> bool:
    """Whether the text of a number or of a yes or no can hold this one. The
    server compares those as text too."""
    return bool(_NUMBER_TEXT.fullmatch(text)) or any(
        text.lower() in word for word in ("true", "false", "nan", "inf", "-inf")
    )


def _answer_operands(op: str, raw: Any, kind: str) -> list[Any]:
    """The values of a comparison with the answer of a score, checked as the
    trace list checks them (``trace_view_helpers._operands``). ``op`` is the one
    that was asked, not its positive form: a value that is dropped from a
    negated comparison would match every answer."""
    listed = op in {"in", "not_in", "between", "not_between"}
    values = raw if listed else [raw]
    if not isinstance(values, (list, tuple)) or not values:
        raise UnsupportedFilterShapeError(f"{op} requires values")
    if op in {"between", "not_between"} and len(values) != 2:
        raise UnsupportedFilterShapeError(f"{op} requires two values")
    # ``""`` is a value of a text equality.
    blank_ok = kind == "text" and op in {"equals", "not_equals", "in", "not_in"}
    if any(value is None or (value == "" and not blank_ok) for value in values):
        raise UnsupportedFilterShapeError(f"{op} requires a value")
    if kind == "number":
        return [_number(value) for value in values]
    if not all(isinstance(value, str) for value in values):
        raise UnsupportedFilterShapeError("text values must be strings")
    return list(values)


def _answer_match(
    bound: _Bound, expression: str, op: str, raw: Any, kind: str
) -> str:
    """The positive form of ``op`` over the ``number`` or ``text`` answer of a
    score; the caller negates it."""
    values, positive = _answer_operands(op, raw, kind), _NEGATED.get(op, op)
    if kind == "text":
        return _texts_match(bound, expression, positive, values)
    operand = values if positive in {"in", "between"} else values[0]
    return _number_match(bound, expression, positive, operand)


def _any_of(conditions: Sequence[str]) -> str:
    """The conditions joined by OR as a balanced tree: the server refuses a
    chain of some hundred as nested too deeply."""
    if len(conditions) <= 16:
        return " OR ".join(conditions) or "0 = 1"
    half = len(conditions) // 2
    return f"({_any_of(conditions[:half])}) OR ({_any_of(conditions[half:])})"


def _number_sql(bound: _Bound, value: float) -> str:
    """A number of a filter. The server cannot read a large one as a parameter."""
    if is_large_number(value):
        return large_number_sql(value, lambda part: bound.value(part, "Float64"))
    return bound.value(value)


def _number_match(bound: _Bound, expression: str, op: str, value: Any) -> str:
    if op == "between":
        low, high = (_number_sql(bound, _number(one)) for one in _range(value))
        return f"{expression} >= {low} AND {expression} <= {high}"
    if op == "in":
        values = [_number(one) for one in _as_list(value)]
        if not values:
            return "0 = 1"
        if any(map(is_large_number, values)):
            listed = ", ".join(_number_sql(bound, one) for one in values)
            return f"{expression} IN [{listed}]"
        return f"{expression} IN {bound.value(values, 'Array(Float64)')}"
    if op not in _COMPARE:
        raise UnsupportedFilterShapeError("unsupported number operator")
    return f"{expression} {_COMPARE[op]} {_number_sql(bound, _number(value))}"


def _boolean_match(bound: _Bound, expression: str, op: str, value: Any) -> str:
    if op not in {"equals", "in"}:
        raise UnsupportedFilterShapeError("unsupported boolean operator")
    values = dict.fromkeys(_boolean(one) for one in _as_list(value))
    return _any_of([f"{expression} = {bound.value(one)}" for one in values])


def computed_condition(
    bound: _Bound,
    column: str,
    config: Mapping[str, Any],
    *,
    kind: str,
) -> str:
    """A filter on a column the statement computed. ``kind`` is ``number``,
    ``text``, ``id`` (compared exactly) or ``time`` (epoch microseconds). A row
    without the value matches ``is_null`` only."""
    op, value = _filter_op(config), _filter_value(config)
    empty = f"{column} IS NULL"
    if kind in {"text", "id"}:
        empty = f"({empty} OR {column} = '')"
    if op == "is_null":
        return empty
    if op == "is_not_null":
        return f"NOT ({empty})"
    positive = _NEGATED.get(op, op)
    if kind == "id" and positive in {"equals", "in"}:
        matched = f"{column} IN {bound.texts(_as_list(value))}"
    elif kind in {"text", "id"}:
        matched = _text_match(bound, column, positive, value)
    elif kind == "number":
        matched = _number_match(bound, column, positive, value)
    else:

        def micros(one: Any) -> int:
            return to_ns(parse_time(one)) // 1000

        if positive == "between":
            low, high = map(micros, _range(value))
            matched = (
                f"{column} >= {bound.value(low)} AND {column} <= {bound.value(high)}"
            )
        elif positive == "in":
            moments = [micros(one) for one in _as_list(value)]
            matched = (
                f"{column} IN {bound.value(moments, 'Array(Int64)')}"
                if moments
                else "0 = 1"
            )
        elif positive in _COMPARE:
            matched = f"{column} {_COMPARE[positive]} {bound.value(micros(value))}"
        else:
            raise UnsupportedFilterShapeError("unsupported time operator")
    if positive != op:
        return f"(NOT ({empty}) AND NOT ({matched}))"
    return f"({matched})"


def survivor_map_sql(table: str, projects: str) -> str:
    """``any_id`` and ``survivor`` of every id a migration merged: the smallest
    old id of its group, as ``TrajectDbSpanReader.remap_groups`` picks it. Rows
    written before the table knew its project have ``''`` there."""
    if table not in (SESSION_REMAP, USER_REMAP):
        raise ValueError("not a remap table")
    # As ``merged_ids.survivor_map_sql``: one read and no UNION. A statement has
    # this map several times for each annotation filter, and TrajectDB 1.14.8
    # refuses one with more than 32 set operations.
    return f"""
        SELECT any_id, min(first_id) AS survivor FROM (
            SELECT arrayJoin(arrayConcat(groupArray(old_id), [new_id])) AS any_id,
                min(old_id) AS first_id
            FROM {table} WHERE (project_id IN {projects} OR project_id = '')
            GROUP BY new_id
        ) AS every_id
        GROUP BY any_id
    """  # noqa: S608 - fixed SQL


# Usage of one trace. A span marked ``none`` adds nothing. A summary span (a
# framework's run span that repeats the usage of the model calls below it) is
# left out when the trace also has usage from model calls.
_BILLABLE = (
    "(attributes['fi.usage.contribution'] IS NULL "
    "OR attributes['fi.usage.contribution'] != 'none')"
)
_SUMMARY = (
    f"(kind != 'LLM' AND (name = '{_SUMMARY_NAME}' "
    "OR attributes['gen_ai.operation.name'] = 'invoke_agent'))"
)
_UNPRICED = (
    "(attributes['fi.cost.kind'] = 'unknown' AND (kind = 'LLM' OR total_tokens > 0 "
    "OR attributes['fi.usage.scope'] = 'turn'))"
)
_PRICED = (
    "((attributes['fi.cost.kind'] IS NULL OR attributes['fi.cost.kind'] != 'unknown') "
    "AND (kind = 'LLM' OR total_tokens > 0 OR cost_usd != 0 "
    "OR attributes['fi.usage.scope'] = 'turn' "
    "OR attributes['fi.cost.kind'] IN ('provider_reported', 'estimated')))"
)
_USAGE_SOURCES = {
    # A total sent without its input and output is stored as 0 and left in the
    # attribute (``span_reader.REPORTED_TOKENS_SUM``).
    "tokens": (
        "sumIf(total_tokens, {where}) + ifNull(sumIf("
        "attributes['gen_ai.usage.total_tokens'], {where} AND total_tokens = 0), 0)"
    ),
    "input_tokens": "sumIf(input_tokens, {where})",
    "output_tokens": "sumIf(output_tokens, {where})",
    "cost": "sumIf(cost_usd, {where})",
    "unpriced": "countIf({where} AND " + _UNPRICED + ")",
    "priced": "countIf({where} AND " + _PRICED + ")",
}


_CORE_PRICED: Final = "(kind = 'LLM' OR total_tokens > 0 OR cost_usd != 0)"
_EXTRA_PRICED: Final = (
    "(kind != 'LLM' AND total_tokens = 0 AND cost_usd = 0 "
    f"AND {_BILLABLE} "
    "AND (attributes['fi.cost.kind'] IS NULL OR attributes['fi.cost.kind'] != 'unknown') "
    "AND (attributes['fi.usage.scope'] = 'turn' "
    "OR attributes['fi.cost.kind'] IN ('provider_reported', 'estimated')))"
)


def _usage_delta_ctes(
    raw_col: str,
    scope: str,
    *,
    per_project: bool,
    include_priced: bool,
    include_session_extras: bool,
) -> str:
    """Sparse delta CTEs ending in ``usage_delta``, keyed by surviving ``k``.

    Replaces the 15 shredded-attribute ``sumIf``/``countIf`` columns on the main
    scan so ``base_raw`` reads pure core columns on TrajectDB's single-key
    Path 4.0 while keeping exact parity for non-billable spans, reported-only
    tokens, unknown/extra price facts, and repeating summary wrappers.
    Requires ``rmap`` (``any_id, survivor``) to be in scope.
    """
    pid_sel = ", project_id AS pid" if per_project else ""
    pid_grp = ", pid" if per_project else ""
    pid_join = " AND sp.pid = sg.pid" if per_project else ""
    s_priced_sel = f", countIf({_PRICED}) AS s_priced" if include_priced else ""

    priced_nb = f", -countIf({_CORE_PRICED}) AS d_priced" if include_priced else ""
    priced_zero = ", 0 AS d_priced" if include_priced else ""
    priced_unk = f", -countIf({_CORE_PRICED}) AS d_priced" if include_priced else ""
    priced_sum = ", -sum(sg.s_priced) AS d_priced" if include_priced else ""

    sess_nb = (
        ", -countIf(kind = 'LLM') AS d_model_calls, "
        "countIf(attributes['fi.usage.scope'] = 'turn') AS d_source_summaries"
        if include_session_extras
        else ""
    )
    sess_zero = (
        ", 0 AS d_model_calls, 0 AS d_source_summaries"
        if include_session_extras
        else ""
    )

    branches = [
        f"""SELECT {raw_col} AS raw,
                -sum(cost_usd) AS d_cost, -sum(total_tokens) AS d_tokens,
                -sum(input_tokens) AS d_input, -sum(output_tokens) AS d_output,
                0 AS d_unpriced{priced_nb}{sess_nb}
            FROM spans
            WHERE {scope} AND attributes['fi.usage.contribution'] = 'none'
            GROUP BY raw""",
        f"""SELECT {raw_col} AS raw,
                0 AS d_cost, sum(attributes['gen_ai.usage.total_tokens']) AS d_tokens,
                0 AS d_input, 0 AS d_output, 0 AS d_unpriced{priced_zero}{sess_zero}
            FROM spans
            WHERE {scope} AND total_tokens = 0
              AND attributes['gen_ai.usage.total_tokens'] IS NOT NULL AND {_BILLABLE}
            GROUP BY raw""",
        f"""SELECT {raw_col} AS raw,
                0 AS d_cost, 0 AS d_tokens, 0 AS d_input, 0 AS d_output,
                countIf(kind = 'LLM' OR total_tokens > 0
                    OR attributes['fi.usage.scope'] = 'turn') AS d_unpriced{priced_unk}{sess_zero}
            FROM spans
            WHERE {scope} AND {_BILLABLE} AND attributes['fi.cost.kind'] = 'unknown'
            GROUP BY raw""",
    ]
    if include_priced:
        branches.append(
            f"""SELECT {raw_col} AS raw,
                0 AS d_cost, 0 AS d_tokens, 0 AS d_input, 0 AS d_output,
                0 AS d_unpriced, count() AS d_priced{sess_zero}
            FROM spans
            WHERE {scope} AND {_EXTRA_PRICED}
            GROUP BY raw"""
        )
    branches.append(
        f"""SELECT sg.raw AS raw,
                -sum(sg.s_cost) AS d_cost, -sum(sg.s_tokens) AS d_tokens,
                -sum(sg.s_input) AS d_input, -sum(sg.s_output) AS d_output,
                -sum(sg.s_unpriced) AS d_unpriced{priced_sum}{sess_zero}
            FROM summary_groups AS sg
            INNER JOIN summary_paid AS sp
                ON sp.raw = sg.raw AND sp.tid = sg.tid{pid_join}
            GROUP BY sg.raw"""
    )

    extra_sum = ""
    if include_priced:
        extra_sum += ", sum(d.d_priced) AS d_priced"
    if include_session_extras:
        extra_sum += (
            ", sum(d.d_model_calls) AS d_model_calls, "
            "sum(d.d_source_summaries) AS d_source_summaries"
        )

    return f"""sum_tids AS (
            SELECT trace_id AS tid
            FROM spans
            WHERE {scope} AND {_BILLABLE} AND {_SUMMARY}
            GROUP BY tid
        ), summary_groups AS (
            SELECT {raw_col} AS raw, trace_id AS tid{pid_sel},
                sum(cost_usd) AS s_cost,
                sum(total_tokens) + ifNull(sumIf(
                    attributes['gen_ai.usage.total_tokens'], total_tokens = 0), 0) AS s_tokens,
                sum(input_tokens) AS s_input, sum(output_tokens) AS s_output,
                countIf({_UNPRICED}) AS s_unpriced{s_priced_sel}
            FROM spans
            WHERE (SELECT count() FROM sum_tids) > 0
              AND {scope} AND {_BILLABLE} AND {_SUMMARY}
              AND trace_id IN (SELECT tid FROM sum_tids)
            GROUP BY raw, tid{pid_grp}
        ), summary_paid AS (
            SELECT {raw_col} AS raw, trace_id AS tid{pid_sel}
            FROM spans
            WHERE (SELECT count() FROM sum_tids) > 0
              AND {scope} AND kind = 'LLM' AND {_BILLABLE}
              AND (total_tokens > 0 OR cost_usd > 0)
              AND trace_id IN (SELECT tid FROM sum_tids)
            GROUP BY raw, tid{pid_grp}
        ), raw_usage_deltas AS (
            {" UNION ALL ".join(branches)}
        ), usage_delta AS (
            SELECT ifNull(active_rmap.survivor, d.raw) AS k,
                sum(d.d_cost) AS d_cost, sum(d.d_tokens) AS d_tokens,
                sum(d.d_input) AS d_input, sum(d.d_output) AS d_output,
                sum(d.d_unpriced) AS d_unpriced{extra_sum}
            FROM raw_usage_deltas AS d
            LEFT JOIN active_rmap ON active_rmap.any_id = d.raw
            GROUP BY k
        )"""  # noqa: S608 - fixed SQL over bound scope


def _usage_columns() -> str:
    """Columns of one ``(owner, trace)`` group, read by ``_usage_sum``."""
    columns = []
    for name, source in _USAGE_SOURCES.items():
        columns.append(f"{source.format(where=_BILLABLE)} AS all_{name}")
        columns.append(
            f"{source.format(where=f'{_BILLABLE} AND {_SUMMARY}')} AS summary_{name}"
        )
    columns.append(
        f"countIf(kind = 'LLM' AND {_BILLABLE} AND (total_tokens > 0 OR cost_usd > 0)) "
        "AS paid_calls"
    )
    columns.append(f"countIf(kind = 'LLM' AND {_BILLABLE}) AS model_calls")
    columns.append(
        "countIf(attributes['fi.usage.contribution'] = 'none' "
        "AND attributes['fi.usage.scope'] = 'turn') AS source_summaries"
    )
    return ", ".join(columns)


def _usage_sum(name: str, alias: str = "x") -> str:
    whole, repeated = f"ifNull({alias}.all_{name}, 0)", f"ifNull({alias}.summary_{name}, 0)"
    total = f"sum({whole} - if({alias}.paid_calls > 0, {repeated}, 0))"
    # As ``base.COST_SUM``: the order of the spans must not show in a total.
    return f"round({total}, 12)" if name == "cost" else total


_NO_TRACES = "SELECT '' AS project_id, '' AS trace_id WHERE 0 = 1"


class EvalConfigs(list[str]):
    """Eval config ids that also know their projects (``homes``, in the same
    order). A page of one project takes a plain list as well."""

    def __init__(self, project_of: Mapping[str, str]) -> None:
        super().__init__(project_of)
        self.homes = list(project_of.values())


class _Page:
    """What the session and the user page share: scope, merged ids and leaves."""

    RAW: str  # the column of ``spans`` that holds the owner's id
    REMAP: str
    NEGATION_IS_ABSENCE: bool  # see the module docstring
    # Whether a span without a model has a model that is not A. ``_base`` then
    # has ``spans_count``.
    EMPTY_IS_ANOTHER = False

    def __init__(
        self,
        *,
        project_ids: Sequence[str],
        filters: Sequence[Mapping[str, Any]] | None,
        window: RequestWindow | None = None,
        eval_configs: Callable[[str], tuple[Sequence[str], str]] | None = None,
        annotation_labels: Sequence[str] | Mapping[str, Sequence[str]] | None = None,
        skill_traces: Callable[[list[Mapping[str, Any]]], Statement] | None = None,
    ) -> None:
        self.project_ids = [str(value) for value in project_ids if value]
        if not self.project_ids:
            raise ValueError("a page needs at least one project")
        self.filters = [item for item in filters or () if isinstance(item, Mapping)]
        self.window = window or RequestWindow.of(self.filters)
        self._eval_configs = eval_configs
        self._annotation_labels = annotation_labels
        self._skill_traces = skill_traces

    # -- scope --------------------------------------------------------------------

    def _start(self) -> _Bound:
        bound = _Bound()
        bound.params["projects"] = list(self.project_ids)
        bound.params["window_start_ns"] = to_ns(self.window.start)
        bound.params["window_end_ns"] = to_ns(self.window.end)
        return bound

    @property
    def window_ns(self) -> tuple[int, int]:
        return to_ns(self.window.start), to_ns(self.window.end)

    def _scope(self, bound: _Bound, *, owned: bool = True) -> str:
        """The live spans of the projects that start in the window; ``owned``
        leaves out those without a session (or user)."""
        parts = [
            "project_id IN {projects:Array(String)}",
            "is_deleted = 0",
            "start_ns >= {window_start_ns:Int64}",
            "start_ns < {window_end_ns:Int64}",
        ]
        for low, high in self.window.excluded:
            parts.append(
                f"(start_ns < {bound.value(to_ns(low))} "
                f"OR start_ns >= {bound.value(to_ns(high))})"
            )
        if owned:
            parts.append(f"{self.RAW} != '' AND {self.RAW} != '{NIL_UUID}'")
        return " AND ".join(parts)

    def _marked_roots(self, scope: str) -> str:
        """The marked roots of ``scope`` by ``raw``, trace (``tid``) and minute
        (``b``): how many (``n``) and their latency together (``took``)."""
        return f"""
            SELECT {self.RAW} AS raw, trace_id AS tid, toStartOfMinute(start_ns) AS b,
                count() AS n, sum(duration_ms) AS took
            FROM spans WHERE {scope} AND {ROOT_MARK_SQL} = '1'
            GROUP BY raw, tid, b
        """  # noqa: S608

    def _root_rows(self, where: str) -> str:
        return (
            f"SELECT {self.RAW} AS raw, trace_id AS tid, start_ns AS st, "  # noqa: S608
            f"duration_ms AS took FROM spans WHERE {where}"
        )

    def _roots(self, bound: _Bound) -> str:
        """``raw``, ``n`` and ``took`` of the owned roots, to be added up.

        Marked roots aggregate directly by ``raw`` on the vectorized Path 4.0
        fast path; legacy unmarked spans are read only when present.
        """
        scope = self._scope(bound)
        older = root_arms(scope)[1]
        return f"""
            SELECT {self.RAW} AS raw, count() AS n, sum(duration_ms) AS took
            FROM spans WHERE {scope} AND {ROOT_MARK_SQL} = '1'
            GROUP BY raw
            UNION ALL
            SELECT {self.RAW} AS raw, count() AS n, sum(duration_ms) AS took
            FROM spans WHERE {scope} AND {older}
            GROUP BY raw
        """  # noqa: S608

    def _first_roots(self, bound: _Bound, only: str = "") -> str:
        """``raw``, ``tid`` and ``took``: the latency of the first owned root of
        each trace. The one root of a minute is known from the sums; where two
        began in one minute, the roots of that trace are read."""
        scope = self._scope(bound) + only
        minutes, (marked, older) = self._marked_roots(scope), root_arms(scope)
        shared = f"SELECT tid FROM ({minutes}) AS m WHERE n > 1 GROUP BY tid"  # noqa: S608
        return f"""
            SELECT raw, tid, argMin(took, st) AS took FROM (
                SELECT raw, tid, b AS st, took FROM ({minutes}) AS alone WHERE n = 1
                UNION ALL {self._root_rows(f"{scope} AND trace_id IN ({shared}) AND {marked}")}
                UNION ALL {self._root_rows(f"{scope} AND {older}")}
            ) AS found GROUP BY raw, tid
        """  # noqa: S608

    def _latency_by_owner(self, bound: _Bound, only: str = "") -> str:
        """Per surviving owner ``k``, the mean latency of each trace's first
        owned root.

        Single-root marked traces (the common case) aggregate directly by
        ``raw`` on Path 4.0; only multi-root traces (found via Path 4.6
        ``GROUP BY trace_id HAVING count() > 1``) and legacy unmarked roots are
        corrected in guarded delta CTEs.
        """
        scope = self._scope(bound) + only
        older = root_arms(scope)[1]
        return f"""
            WITH rmap AS (
                SELECT any_id, survivor FROM ({self._map(self.REMAP)}) AS rm
            ), marked_agg AS (
                SELECT {self.RAW} AS raw, count() AS n, sum(duration_ms) AS took
                FROM spans WHERE {scope} AND {ROOT_MARK_SQL} = '1'
                GROUP BY raw
            ), multi_marked AS (
                SELECT trace_id AS tid
                FROM spans WHERE {scope} AND {ROOT_MARK_SQL} = '1'
                GROUP BY tid HAVING count() > 1
            ), older_roots AS (
                SELECT {self.RAW} AS raw, trace_id AS tid, start_ns AS st,
                    span_id AS sid, duration_ms AS took
                FROM spans WHERE {scope} AND {older}
            ), mixed_traces AS (
                SELECT trace_id AS tid
                FROM spans
                WHERE (SELECT count() FROM older_roots) > 0
                  AND {scope} AND {ROOT_MARK_SQL} = '1'
                  AND trace_id IN (SELECT tid FROM older_roots)
                GROUP BY tid
            ), fix_traces AS (
                SELECT tid FROM multi_marked
                UNION ALL
                SELECT tid FROM mixed_traces
            ), fix_marked AS (
                SELECT {self.RAW} AS raw, trace_id AS tid, start_ns AS st,
                    span_id AS sid, duration_ms AS took
                FROM spans
                WHERE (SELECT count() FROM fix_traces) > 0
                  AND {scope} AND {ROOT_MARK_SQL} = '1'
                  AND trace_id IN (SELECT tid FROM fix_traces)
            ), fix_drop AS (
                SELECT raw, -count() AS n, -sum(took) AS took
                FROM fix_marked GROUP BY raw
            ), fix_add AS (
                SELECT raw, count() AS n, sum(first_took) AS took FROM (
                    SELECT raw, tid, argMin(took, (st, sid)) AS first_took FROM (
                        SELECT raw, tid, st, sid, took FROM fix_marked
                        UNION ALL
                        SELECT raw, tid, st, sid, took FROM older_roots
                        WHERE (SELECT count() FROM mixed_traces) > 0
                          AND tid IN (SELECT tid FROM mixed_traces)
                    ) AS combined GROUP BY raw, tid
                ) AS firsts GROUP BY raw
            ), pure_older AS (
                SELECT raw, count() AS n, sum(first_took) AS took FROM (
                    SELECT raw, tid, argMin(took, (st, sid)) AS first_took
                    FROM older_roots
                    WHERE (SELECT count() FROM mixed_traces) = 0
                       OR tid NOT IN (SELECT tid FROM mixed_traces)
                    GROUP BY raw, tid
                ) AS ofirsts GROUP BY raw
            ), parts AS (
                SELECT raw, n, took FROM marked_agg
                UNION ALL SELECT raw, n, took FROM fix_drop
                UNION ALL SELECT raw, n, took FROM fix_add
                UNION ALL SELECT raw, n, took FROM pure_older
            ), active_rmap AS (
                SELECT any_id, survivor FROM rmap
                WHERE any_id IN (SELECT raw FROM parts)
            )
            SELECT k, sum(took) / nullIf(sum(n), 0) AS avg_trace_latency FROM (
                SELECT raw AS k, n, took FROM parts
                WHERE (SELECT count() FROM active_rmap) = 0
                UNION ALL
                SELECT ifNull(active_rmap.survivor, p.raw) AS k, p.n AS n, p.took AS took
                FROM parts AS p LEFT JOIN active_rmap ON active_rmap.any_id = p.raw
                WHERE (SELECT count() FROM active_rmap) > 0
            ) AS merged GROUP BY k HAVING sum(n) > 0
        """  # noqa: S608

    @staticmethod
    def _map(table: str) -> str:
        return survivor_map_sql(table, "{projects:Array(String)}")

    def _merged(self, inner: str, columns: str) -> str:
        """``inner`` (with the owner's id as ``raw``) by surviving id ``k``."""
        return (
            f"SELECT ifNull(ids.survivor, x.raw) AS k, {columns} "  # noqa: S608
            f"FROM ({inner}) AS x LEFT JOIN ({self._map(self.REMAP)}) AS ids "
            "ON ids.any_id = x.raw GROUP BY k"
        )

    def _survivors(self, bound: _Bound, table: str, ids: Sequence[Any]) -> str:
        """The surviving ids of users (sessions) that are asked for by any id."""
        return f"""(
            SELECT ifNull(ids.survivor, asked.id)
            FROM (SELECT arrayJoin({bound.texts(ids)}) AS id) AS asked
            LEFT JOIN ({self._map(table)}) AS ids ON ids.any_id = asked.id
        )"""  # noqa: S608

    # -- leaves ---------------------------------------------------------------------

    def _spans_with(self, bound: _Bound, condition: str | _TypedTest) -> str:
        """Per owner, how many spans meet ``condition`` and the newest one."""
        if isinstance(condition, _TypedTest):
            near = (
                f"SELECT {self.RAW} AS raw, start_ns, {condition.value} AS held "  # noqa: S608
                f"FROM spans WHERE {self._scope(bound)} AND ({condition.where})"
            )
            return self._merged(
                "SELECT raw, count() AS n, max(start_ns) AS newest "  # noqa: S608
                f"FROM ({near}) AS near WHERE {condition.exact} GROUP BY raw",
                "sum(x.n) AS n, max(x.newest) AS newest",
            )
        return self._merged(
            f"SELECT {self.RAW} AS raw, count() AS n, max(start_ns) AS newest "  # noqa: S608
            f"FROM spans WHERE {self._scope(bound)} AND ({condition}) GROUP BY raw",
            "sum(x.n) AS n, max(x.newest) AS newest",
        )

    def _attribute(
        self, bound: _Bound, item: Mapping[str, Any]
    ) -> tuple[str | _TypedTest, str | _TypedTest, bool]:
        """``(condition of a match, condition of presence, negated)`` of a
        custom attribute."""
        key = filter_column(item)
        config = filter_config(item)
        op, value, kind = _filter_op(config), _filter_value(config), _filter_type(config)
        name = bound.value(key, "String")
        positive = _NEGATED.get(op, op)
        negated = positive != op
        if kind in {"array", "map", "object", "json"}:
            # The same text as the column of that name, which is only read with
            # the whole span.
            raw = f"JSONExtractRaw(ifNull(attributes['attributes_extra'], ''), {name})"
            if kind == "array":
                present = f"startsWith({raw}, '[')"
            else:
                present = f"startsWith({raw}, '{{')"
            if op in {"is_null", "is_not_null"}:
                return present, present, False
            matched = self._json_match(bound, raw, kind, positive, config)
            return f"{present} AND ({matched})", present, negated
        overflow = _is_overflow_key(key)
        if overflow:
            extra = "ifNull(attributes['attributes_extra'], '')"
            raw = f"JSONExtractRaw({extra}, {name})"
            present: str | _TypedTest = f"ifNull({raw}, '') NOT IN ('', 'null')"
        else:
            expression = f"attributes[{name}]"
            present = f"{expression} IS NOT NULL"
        if op in {"is_null", "is_not_null"}:
            return present, present, False
        types = config.get("attribute_value_types", config.get("attributeValueTypes"))
        values = value if isinstance(value, (list, tuple)) else [value]
        picked: list[tuple[Any, str]] | None = None
        if isinstance(types, (list, tuple)) and types and len(types) == len(values):
            if positive not in {"equals", "in", "contains"}:
                raise UnsupportedFilterShapeError("typed values need an exact operator")
            picked = [
                (one, _stored_kind(str(one_type or kind)))
                for one, one_type in zip(values, types, strict=True)
            ]
        if overflow:
            if picked is not None:
                choices = _any_of(
                    [
                        self._json_typed_value(
                            bound, extra, name, raw, positive, one, one_kind
                        )
                        for one, one_kind in picked
                    ]
                )
                matched: str | _TypedTest = f"{present} AND ({choices})"
                if negated:
                    jtype = f"JSONType({extra}, {name})"
                    of_kinds = [
                        f"{jtype} IN {_JSON_STORED_TYPES[one_kind]}"
                        for one_kind in dict.fromkeys(
                            one_kind for _, one_kind in picked
                        )
                    ]
                    present = f"({present}) AND ({_any_of(of_kinds)})"
                return matched, present, negated
            matched = self._json_match(bound, raw, kind, positive, config)
            return f"{present} AND ({matched})", present, negated
        if picked is not None:
            matched = self._typed_match(bound, expression, positive, picked)
            if negated:
                # A value of a type that was not picked is no value here.
                of_kinds = [
                    f"toTypeName(held) IN {_STORED_TYPES[one]}"
                    for one in dict.fromkeys(one_kind for _, one_kind in picked)
                ]
                present = _TypedTest(present, expression, f"({_any_of(of_kinds)})")
        elif kind in _NUMBER_TYPES:
            matched = _number_match(bound, expression, positive, value)
        elif kind in _BOOLEAN_TYPES:
            matched = _boolean_match(bound, expression, positive, value)
        elif kind in _TEXT_TYPES:
            matched = _text_match(bound, expression, positive, value)
        else:
            raise UnsupportedFilterShapeError("unsupported attribute type")
        return matched, present, negated

    @staticmethod
    def _json_typed_value(
        bound: _Bound,
        extra: str,
        name: str,
        raw: str,
        op: str,
        value: Any,
        kind: str,
    ) -> str:
        jtype = f"JSONType({extra}, {name})"
        if kind == "number":
            return (
                f"({jtype} IN {_JSON_STORED_TYPES['number']} "
                f"AND ({_number_match(bound, f'JSONExtractFloat({extra}, {name})', 'equals', value)}))"
            )
        if kind == "boolean":
            wanted = bound.value("true" if _boolean(value) else "false", "String")
            return f"({jtype} IN {_JSON_STORED_TYPES['boolean']} AND {raw} = {wanted})"
        text_op = "equals" if op == "in" else op
        operands = _answer_operands(text_op, value, "text")
        return (
            f"({jtype} IN {_JSON_STORED_TYPES['text']} "
            f"AND ({_texts_match(bound, f'JSONExtractString({extra}, {name})', text_op, operands)}))"
        )

    def _typed_match(
        self, bound: _Bound, expression: str, op: str, picked: Sequence[tuple[Any, str]]
    ) -> str | _TypedTest:
        """The attribute is one of the picked ``(value, type)``, and is stored as
        a value of that type."""
        cheap = _any_of(
            [self._typed_value(bound, expression, op, one, kind) for one, kind in picked]
        )
        if all(kind == "text" and not _in_a_scalar(str(one)) for one, kind in picked):
            # No number and no yes or no reads like these texts.
            return cheap
        exact = _any_of(
            [
                f"(toTypeName(held) IN {_STORED_TYPES[kind]} "
                f"AND ({self._typed_value(bound, 'held', op, one, kind)}))"
                for one, kind in picked
            ]
        )
        return _TypedTest(cheap, expression, f"({exact})")

    @staticmethod
    def _typed_value(bound: _Bound, expression: str, op: str, value: Any, kind: str) -> str:
        if kind == "number":
            return _number_match(bound, expression, "equals", value)
        if kind == "boolean":
            return _boolean_match(bound, expression, "equals", value)
        # ``""`` is a value of a text equality, and is matched as one.
        op = "equals" if op == "in" else op
        return _texts_match(bound, expression, op, _answer_operands(op, value, kind))

    @staticmethod
    def _json_match(
        bound: _Bound, raw: str, kind: str, op: str, config: Mapping[str, Any]
    ) -> str:
        """A list or an object among the attributes. Members are compared as
        JSON, so ``1``, ``1.0``, ``"1"`` and ``true`` are four values."""
        value = _filter_value(config)
        if kind == "array":
            if op not in {"contains", "in", "equals"}:
                raise UnsupportedFilterShapeError("unsupported array operator")
            types = config.get("attribute_value_types", config.get("attributeValueTypes"))
            values = list(value) if isinstance(value, (list, tuple)) else [value]
            if not isinstance(types, (list, tuple)) or len(types) != len(values):
                types = [None] * len(values)
            wanted = []
            for one, one_type in zip(values, types, strict=True):
                if one_type in {"integer", "unsigned_integer"}:
                    one = int(_number(one))
                elif one_type in _NUMBER_TYPES:
                    one = _number(one)
                elif one_type in _BOOLEAN_TYPES:
                    one = _boolean(one)
                wanted.append(json.dumps(one, ensure_ascii=False))
            return (
                f"arrayExists(member -> indexOf({bound.texts(wanted)}, member) > 0, "
                f"ifNull(JSONExtractArrayRaw({raw}), []))"
            )
        if kind in {"map", "object", "json"}:
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError as exc:
                    raise UnsupportedFilterShapeError("unreadable object value") from exc
            if not isinstance(value, Mapping) or op not in {"contains", "equals"}:
                raise UnsupportedFilterShapeError("an object filter needs an object")
            members = [
                f"JSONExtractRaw({raw}, {bound.value(name, 'String')}) = "
                f"{bound.value(json.dumps(member, ensure_ascii=False))}"
                for name, member in value.items()
            ]
            if op == "equals":
                members.append(f"JSONLength({raw}) = {bound.value(len(value))}")
            return " AND ".join(members) or "0 = 1"
        # A text the writer keeps among the overflow is a JSON string there.
        plain = f"ifNull(JSONExtract({raw}, 'String'), {raw})"
        return _text_match(bound, plain, op, value)

    def _dimension(self, bound: _Bound, item: Mapping[str, Any]) -> tuple[str, str, bool]:
        """As ``_attribute``, of a span dimension. An empty text is no value."""
        config, column = filter_config(item), filter_column(item)
        expression = SPAN_DIMENSIONS[column]
        op = _filter_op(config)
        present = f"{expression} != ''"
        if column == "trace_name":
            present = f"({present}) OR ({_UNNAMED_ROOT} AND name != '')"
        if op in {"is_null", "is_not_null"}:
            return present, present, False
        positive, value = _NEGATED.get(op, op), _filter_value(config)
        matched = _text_match(bound, expression, positive, value)
        if column == "trace_name":
            by_root = _text_match(bound, "name", positive, value)
            matched = f"({matched}) OR ({_UNNAMED_ROOT} AND ({by_root}))"
        return matched, present, positive != op

    def _leaf_joins(
        self, bound: _Bound, items: Iterable[tuple[int, Mapping[str, Any]]]
    ) -> tuple[list[str], list[str]]:
        """``(joins, conditions)`` that hold the owners ``base`` to the leaves."""
        joins: list[str] = []
        conditions: list[str] = []

        def join(relation: str, alias: str) -> str:
            joins.append(f"LEFT JOIN ({relation}) AS {alias} ON {alias}.k = base.k")
            return alias

        skills: list[Mapping[str, Any]] = []
        for index, item in items:
            kind, column = filter_col_type(item), filter_column(item)
            if kind == "SKILL":
                skills.append(item)
                continue
            if kind in _RELATION_TYPES or (
                kind != "SPAN_ATTRIBUTE"
                and (column in _ANNOTATION_COLUMNS or column == "has_eval")
            ):
                self._relation_leaf(bound, index, item, join, conditions)
                continue
            # Every span is asked, also one that has no value.
            every = False
            if kind == "SPAN_ATTRIBUTE" or self._is_custom_attribute(item):
                matched, present, negated = self._attribute(bound, item)
                absence = self.NEGATION_IS_ABSENCE
            elif column in SPAN_DIMENSIONS:
                matched, present, negated = self._dimension(bound, item)
                absence = False
                # A span below the root says nothing about the trace's name.
                every = self.EMPTY_IS_ANOTHER and column != "trace_name"
            else:
                self._other_leaf(bound, index, item, join, conditions)
                continue
            op = _filter_op(filter_config(item))
            if op == "is_null":
                alias = join(self._spans_with(bound, present), f"leaf{index}")
                conditions.append(
                    f"base.spans_count > ifNull({alias}.n, 0)"
                    if every
                    else f"{alias}.k IS NULL"
                )
                continue
            hit = join(self._spans_with(bound, matched), f"leaf{index}")
            if not negated:
                conditions.append(f"{hit}.k IS NOT NULL")
                continue
            if every:
                conditions.append(f"base.spans_count > ifNull({hit}.n, 0)")
                continue
            held = join(self._spans_with(bound, present), f"held{index}")
            if absence:
                conditions.append(f"{held}.k IS NOT NULL AND {hit}.k IS NULL")
            else:
                # A span has another value when fewer match than have one.
                conditions.append(f"ifNull({held}.n, 0) > ifNull({hit}.n, 0)")
        if skills:
            if self._skill_traces is None:
                raise UnsupportedFilterShapeError("skill filters are not available here")
            sql, params = self._skill_traces(skills)
            bound.params.update(params)
            alias = join(self._owners_of_traces(bound, sql, present=True), "skills")
            conditions.append(f"{alias}.k IS NOT NULL")
        return joins, conditions

    def _is_custom_attribute(self, item: Mapping[str, Any]) -> bool:
        """Whether an unknown column is a custom attribute by its own name."""
        property_id = str(item.get("property_id") or item.get("propertyId") or "")
        return property_id.startswith("custom_attribute:")

    def _other_leaf(self, bound, index, item, join, conditions) -> None:
        """A native span column this module does not treat itself (tags,
        environment, latency, ...), compiled by the shared compiler, or a value
        of a voice call, read as the call list shows it."""
        if (call := self._call_predicate(bound, item)) is not None:
            alias = join(self._spans_with(bound, call), f"leaf{index}")
            conditions.append(f"{alias}.k IS NOT NULL")
            return
        compiler = TrajectDbFilterCompiler(alias="")
        predicate, params = compiler.compile([dict(item)], strict=True)
        # Its parameter names start again for every compiler.
        for name in sorted(params, key=len, reverse=True):
            predicate = predicate.replace(f"{{{name}:", f"{{leaf{index}_{name}:")
        bound.params.update({f"leaf{index}_{k}": v for k, v in params.items()})
        alias = join(self._spans_with(bound, predicate), f"leaf{index}")
        conditions.append(f"{alias}.k IS NOT NULL")

    @staticmethod
    def _call_predicate(bound: _Bound, item: Mapping[str, Any]) -> str | None:
        """The root of a voice call whose ``call_status``, ``ended_reason``, ...
        meets the filter; None when the filter is not of a call's value."""
        from tracer.services.trajectdb.query_builders.trace_view_helpers import (
            VOICE_NUMBER_METRICS,
            VOICE_TEXT_METRICS,
        )

        column, config = filter_column(item), filter_config(item)
        kind = "text" if column in VOICE_TEXT_METRICS else "number"
        value = VOICE_TEXT_METRICS.get(column) or VOICE_NUMBER_METRICS.get(column)
        if value is None:
            return None
        test = computed_condition(bound, f"({value})", config, kind=kind)
        return (
            "attributes['observation_type'] = 'conversation' "
            f"AND parent_span_id IS NULL AND ({test})"
        )

    # -- evals and annotations ----------------------------------------------------------

    def _owned_traces(self, bound: _Bound) -> str:
        """``raw``, ``pid`` and ``tid``: which owner holds which trace. Two
        projects can hold the same trace id, so a trace is always the pair."""
        return (
            f"SELECT {self.RAW} AS raw, project_id AS pid, trace_id AS tid FROM spans "  # noqa: S608
            f"WHERE {self._scope(bound)} GROUP BY raw, pid, tid"
        )

    def _owners_of_traces(self, bound: _Bound, traces: str, *, present: bool) -> str:
        """The owners with a trace that is (``present``) or is not in
        ``traces``, a relation of ``project_id`` and ``trace_id``."""
        inner = f"""
            SELECT owned.raw AS raw FROM ({self._owned_traces(bound)}) AS owned
            LEFT JOIN (
                SELECT trace_id AS hit, groupUniqArray(project_id) AS homes
                FROM ({traces}) AS listed GROUP BY hit
            ) AS hits ON hits.hit = owned.tid
            WHERE ifNull(indexOf(hits.homes, owned.pid), 0) {">" if present else "="} 0
            GROUP BY raw
        """  # noqa: S608
        return self._merged(inner, "count() AS n")

    def _owners_with_no_hit(self, bound: _Bound, traces: str) -> str:
        """The owners with at least one trace in ``traces`` (``project_id``,
        ``trace_id``, ``any_hit``) and none of them marked ``any_hit > 0``."""
        inner = f"""
            SELECT owned.raw AS raw, max(hits.any_hit) AS any_hit
            FROM ({self._owned_traces(bound)}) AS owned
            INNER JOIN ({traces}) AS hits ON hits.trace_id = owned.tid
            WHERE hits.project_id = owned.pid
            GROUP BY raw
        """  # noqa: S608
        return f"""
            SELECT k FROM ({self._merged(inner, "max(x.any_hit) AS any_hit")}) AS by_owner
            WHERE any_hit = 0
        """  # noqa: S608

    def _relation_leaf(self, bound, index, item, join, conditions) -> None:
        config, column = filter_config(item), filter_column(item)
        op = _filter_op(config)
        if column in {"has_eval", "has_annotation", "my_annotations"} and (
            filter_col_type(item) not in _RELATION_TYPES or column == "has_eval"
        ):
            # A derived flag always has a value.
            if op in {"is_null", "is_not_null"}:
                conditions.append("0 = 1" if op == "is_null" else "1 = 1")
                return
            if op not in {"equals", "not_equals"}:
                raise UnsupportedFilterShapeError("a flag is either true or false")
            wanted = _boolean(_filter_value(config)) == (op == "equals")
            traces = self._flag_traces(bound, column, config)
            relation = self._owners_of_traces(bound, traces, present=wanted)
            alias = join(relation, f"leaf{index}")
            conditions.append(f"{alias}.k IS NOT NULL")
            return
        if filter_col_type(item) == "EVAL_METRIC":
            matched, held, other = self._eval_traces(bound, column, config)
        else:
            matched, held, other = self._annotation_leaf(bound, column, config)
        if op == "is_null":
            alias = join(
                self._owners_of_traces(bound, held, present=self.NEGATION_IS_ABSENCE),
                f"leaf{index}",
            )
            test = "IS NULL" if self.NEGATION_IS_ABSENCE else "IS NOT NULL"
            conditions.append(f"{alias}.k {test}")
            return
        if op == "is_not_null":
            alias = join(self._owners_of_traces(bound, held, present=True), f"leaf{index}")
            conditions.append(f"{alias}.k IS NOT NULL")
            return
        if op in _NEGATED:
            if self.NEGATION_IS_ABSENCE:
                if filter_col_type(item) != "EVAL_METRIC":
                    relation = self._owners_with_no_hit(
                        bound, self._annotation_absence(bound, column, config)
                    )
                    conditions.append(f"{join(relation, f'leaf{index}')}.k IS NOT NULL")
                    return
                hit = join(
                    self._owners_of_traces(bound, matched, present=True), f"leaf{index}"
                )
                have = join(
                    self._owners_of_traces(bound, held, present=True), f"held{index}"
                )
                conditions.append(f"{have}.k IS NOT NULL AND {hit}.k IS NULL")
                return
            relation = self._owners_of_traces(bound, other, present=True)
        else:
            relation = self._owners_of_traces(bound, matched, present=True)
        conditions.append(f"{join(relation, f'leaf{index}')}.k IS NOT NULL")

    def _flag_traces(self, bound: _Bound, column: str, config: Mapping[str, Any]) -> str:
        if column == "has_eval":
            if self._eval_configs is None:
                raise UnsupportedFilterShapeError("eval filters are not available here")
            configs, _ = self._eval_configs("")
            return self._evaluated(bound, configs)
        if column == "my_annotations":
            user = config.get("user_id")
            if not user:
                return _NO_TRACES
            return self._annotated(bound, f"annotator_id = {bound.value(str(user))}")
        labels = self._annotation_labels
        if labels is None:
            return self._annotated(bound, "1 = 1")
        if not isinstance(labels, Mapping):
            return self._fully_annotated(bound, labels)
        # Each project has labels of its own; projects with the same ones share
        # a branch.
        projects_of: dict[tuple[str, ...], list[str]] = {}
        for project_id, own in labels.items():
            key = tuple(sorted({str(label) for label in own}))
            projects_of.setdefault(key, []).append(str(project_id))
        branches = [
            f"SELECT project_id, trace_id FROM ({self._fully_annotated(bound, own)}) "  # noqa: S608
            f"AS marked WHERE project_id IN {bound.texts(projects)}"
            for own, projects in projects_of.items()
            if own
        ]
        return " UNION ALL ".join(branches) or _NO_TRACES

    def _fully_annotated(self, bound: _Bound, labels: Iterable[str]) -> str:
        """The traces with an answer to every one of these labels."""
        wanted = list(dict.fromkeys(str(label) for label in labels))
        if not wanted:
            return _NO_TRACES
        return self._annotated(
            bound,
            f"label_id IN {bound.texts(wanted)}",
            having=f"uniqExact(label_id) >= {bound.value(len(wanted))}",
        )

    def _home_of_eval(self, bound: _Bound, configs: Sequence[str]) -> tuple[str, str]:
        """``(the eval ids, the project of a stored result)``. The table knows
        no project: a result belongs to the project of its eval."""
        homes = getattr(configs, "homes", None)
        if homes is None:
            if configs and len(self.project_ids) > 1:
                raise ValueError("evals of several projects must name their projects")
            homes = self.project_ids[:1] * len(configs)
        ids = bound.texts(configs)
        return ids, (
            f"arrayElement({bound.texts(homes)}, "
            f"indexOf({ids}, ifNull(custom_eval_config_id, '')))"
        )

    def _evaluated(self, bound: _Bound, configs: Sequence[str], where: str = "") -> str:
        """The traces with a live result of these evals."""
        ids, home = self._home_of_eval(bound, configs)
        return (
            f"SELECT {home} AS project_id, "  # noqa: S608
            f"ifNull(trace_id, '') AS trace_id FROM {EVAL_TABLE} "
            f"WHERE {EVAL_LIVE_PREDICATE} AND custom_eval_config_id IN {ids}{where}"
        )

    def _eval_traces(
        self, bound: _Bound, eval_id: str, config: Mapping[str, Any]
    ) -> tuple[str, str, str]:
        """The traces with a matching result of an eval, with any result, and
        with a result that does not match."""
        if self._eval_configs is None:
            raise UnsupportedFilterShapeError("eval filters are not available here")
        configs, output = self._eval_configs(eval_id)
        if not configs:
            # Not an eval of these projects: no trace has it.
            return _NO_TRACES, _NO_TRACES, _NO_TRACES
        held = self._evaluated(bound, configs, f" AND {EVAL_COMPLETED_PREDICATE}")
        op, value = _filter_op(config), _filter_value(config)
        if op in {"is_null", "is_not_null"}:
            return held, held, held
        positive = _NEGATED.get(op, op)
        if output == "PASS_FAIL":
            tokens = {
                **dict.fromkeys(("passed", "pass", "true", "1"), True),
                **dict.fromkeys(("failed", "fail", "false", "0"), False),
            }
            wanted = {
                tokens[text]
                for one in _as_list(value)
                if (text := str(one).strip().lower()) in tokens
            }
            matched = (
                " OR ".join(f"output_bool = {str(one).lower()}" for one in sorted(wanted))
                or "0 = 1"
            )
            held += " AND output_bool IS NOT NULL"
        elif output in {"CHOICE", "CHOICES"}:
            listed = "ifNull(JSONExtract(ifNull(output_str_list, '[]'), 'Array(String)'), [])"
            held += f" AND (notEmpty({listed}) OR ifNull(output_str, '') != '')"
            values = _as_list(value)
            if positive in {"equals", "in"}:
                wanted_choices = bound.texts(values)
                matched = (
                    f"arrayExists(choice -> indexOf({wanted_choices}, choice) > 0, {listed}) "
                    f"OR indexOf({wanted_choices}, ifNull(output_str, '')) > 0"
                )
            else:
                matched = _any_of(
                    [
                        f"arrayExists(choice -> {_text_match(bound, 'choice', positive, one)}, "
                        f"{listed}) OR {_text_match(bound, 'output_str', positive, one)}"
                        for one in values
                    ]
                )
        else:
            # A score is stored from 0 to 1 and shown from 0 to 100.
            if isinstance(value, (list, tuple)):
                value = [_number(one) / 100 for one in value]
            else:
                value = _number(value) / 100
            matched = _number_match(bound, "output_float", positive, value)
            held += " AND output_float IS NOT NULL"
        return f"{held} AND ({matched})", held, f"{held} AND NOT ifNull(({matched}), false)"

    def _annotation_leaf(
        self, bound: _Bound, column: str, config: Mapping[str, Any]
    ) -> tuple[str, str, str]:
        """As ``_eval_traces``, of an annotation label or of who annotated. As in
        the trace list, the annotator of a trace is not A when it is annotated
        and A did none of it; one that names nobody is not by A."""
        op, value, kind = _filter_op(config), _filter_value(config), _filter_type(config)
        if column == "annotator":
            label, held = "1 = 1", self._annotated(bound, "ifNull(annotator_id, '') != ''")
        else:
            label = f"label_id = {bound.value(column.split('**', 1)[0])}"
            held = self._annotated(bound, label)
        if op in {"is_null", "is_not_null"}:
            return held, held, held
        if column == "annotator" or kind == "annotator":
            users = bound.texts(_annotators(value))
            return (
                self._annotated(bound, f"{label} AND annotator_id IN {users}"),
                held,
                self._annotated(
                    bound, label, having=f"countIf(annotator IN {users}) = 0"
                ),
            )
        if kind == "score":
            matched = _score_parts_sql(bound, op, value)
            return (
                self._annotated(bound, f"{label} AND {matched}"),
                held,
                self._annotated(bound, f"{label} AND NOT ifNull(({matched}), false)"),
            )
        matched, answered = _annotation_match(bound, kind, op, value)
        label = f"{label} AND {answered}"
        held = self._annotated(bound, label)
        return (
            self._annotated(bound, f"{label} AND ({matched})"),
            held,
            self._annotated(bound, f"{label} AND NOT ifNull(({matched}), false)"),
        )

    def _annotation_absence(
        self, bound: _Bound, column: str, config: Mapping[str, Any]
    ) -> str:
        """One-pass ``project_id, trace_id, any_hit`` for a negated annotation
        leaf when absence means exclusion: ``any_hit`` is 1 when any matching
        live score on that trace satisfies the positive predicate."""
        op, value, kind = _filter_op(config), _filter_value(config), _filter_type(config)
        label = (
            "1 = 1"
            if column == "annotator"
            else f"label_id = {bound.value(column.split('**', 1)[0])}"
        )
        if column == "annotator" or kind == "annotator":
            users = bound.texts(_annotators(value))
            where = "ifNull(annotator_id, '') != ''" if column == "annotator" else label
            return self._annotated(bound, where, hit_sql=f"annotator_id IN {users}")
        if kind == "score":
            _score_parts_sql(bound, op, value)
            raise UnsupportedFilterShapeError("unsupported annotation score operation")
        matched, answered = _annotation_match(bound, kind, op, value)
        return self._annotated(
            bound, f"{label} AND {answered}", hit_sql=f"ifNull(({matched}), false)"
        )

    def _annotated(
        self, bound: _Bound, where: str, *, having: str = "", hit_sql: str = ""
    ) -> str:
        """The traces with a live annotation that meets ``where``: one of the
        trace, of a span of it, or of the session that holds it. ``having`` is
        over the ``label_id`` and the ``annotator`` of a trace's annotations.
        When ``hit_sql`` is given, also returns ``any_hit`` (1 if any matching
        score meets ``hit_sql``, else 0) so negated owner leaves scan once.

        Only an annotation that names its project counts. Senders choose the ids
        of traces, spans and sessions, so one that names none can be of any
        project that holds the id, also of another organization. The trace list
        finds its owner among all the projects of the organization
        (``ViewFilterCompiler._unstamped``); these pages are not given them."""
        live = (
            "NOT ifNull(deleted, false) AND ifNull(tracer_project_id, '') "
            f"IN {{projects:Array(String)}} AND ({where})"
        )
        hit_home = f", if({hit_sql}, 1, 0) AS is_hit" if hit_sql else ""
        hit_named = ", named.is_hit AS is_hit" if hit_sql else ""
        hit_marked = ", mark.is_hit AS is_hit" if hit_sql else ""
        select_cols = (
            "project_id, trace_id, max(is_hit) AS any_hit"
            if hit_sql
            else "project_id, trace_id"
        )
        # It counts in the project it names only.
        scope = self._scope(bound, owned=False)
        traces = (
            "SELECT project_id AS pid, trace_id AS tid FROM spans "  # noqa: S608
            f"WHERE {scope} AND trace_id != '' GROUP BY pid, tid"
        )
        spans = (
            "SELECT project_id AS pid, span_id AS spid, trace_id AS tid FROM spans "  # noqa: S608
            f"WHERE {scope} AND span_id != '' GROUP BY pid, spid, tid"
        )
        sessions = f"""
            SELECT s.pid AS pid, ifNull(ids.survivor, s.sid) AS sid, s.tid AS tid
            FROM (
                SELECT project_id AS pid, session_id AS sid, trace_id AS tid FROM spans
                WHERE {scope} AND session_id != ''
                GROUP BY pid, sid, tid
            ) AS s
            LEFT JOIN ({self._map(SESSION_REMAP)}) AS ids ON ids.any_id = s.sid
        """  # noqa: S608
        tail = f" HAVING {having}" if having else ""
        return f"""
            SELECT {select_cols} FROM (
                SELECT
                    multiIf(
                        mark.tid_key != '', tr.pid,
                        mark.spid_key != '', sp.pid,
                        se.pid
                    ) AS project_id,
                    multiIf(
                        mark.tid_key != '', tr.tid,
                        mark.spid_key != '', sp.tid,
                        se.tid
                    ) AS trace_id,
                    mark.label_id AS label_id,
                    mark.annotator AS annotator{hit_marked}
                FROM (
                    SELECT
                        named.home AS home,
                        named.label_id AS label_id,
                        named.annotator AS annotator,
                        named.tid_key AS tid_key,
                        named.spid_key AS spid_key,
                        if(named.sid_raw != '', ifNull(kept.survivor, named.sid_raw), '')
                            AS sid_key{hit_named}
                    FROM (
                        SELECT
                            ifNull(tracer_project_id, '') AS home,
                            label_id,
                            ifNull(annotator_id, '') AS annotator,
                            ifNull(trace_id, '') AS tid_key,
                            if(ifNull(trace_id, '') = '', ifNull(observation_span_id, ''), '')
                                AS spid_key,
                            if(ifNull(trace_id, '') = '' AND ifNull(observation_span_id, '') = '',
                               ifNull(trace_session_id, ''), '') AS sid_raw{hit_home}
                        FROM {ANNOTATION_TABLE}
                        WHERE {live}
                          AND (ifNull(trace_id, '') != ''
                               OR ifNull(observation_span_id, '') != ''
                               OR ifNull(trace_session_id, '') != '')
                    ) AS named
                    LEFT JOIN ({self._map(SESSION_REMAP)}) AS kept
                        ON kept.any_id = named.sid_raw
                ) AS mark
                LEFT JOIN ({traces}) AS tr ON tr.tid = mark.tid_key
                LEFT JOIN ({spans}) AS sp ON sp.spid = mark.spid_key
                LEFT JOIN ({sessions}) AS se ON se.sid = mark.sid_key
                WHERE (mark.tid_key != '' AND tr.pid = mark.home)
                   OR (mark.spid_key != '' AND sp.pid = mark.home)
                   OR (mark.sid_key != '' AND se.pid = mark.home)
            ) AS marks
            GROUP BY project_id, trace_id{tail}
        """  # noqa: S608

    # -- ids of a page ----------------------------------------------------------------------

    def raw_ids(self, reader: TrajectDbSpanReader, ids: Iterable[str]) -> list[str]:
        """Every id the spans of these owners can carry."""
        wanted = list(dict.fromkeys(str(value) for value in ids if value))
        if len(wanted) > MAX_PAGE_IDS:
            raise ValueError("a page read has too many ids")
        _, aliases = reader.resolve_ids(self.REMAP, wanted)
        return sorted(aliases)


_SCORE_JSON_NUMBERS = "('Int64', 'UInt64', 'Double')"
_SCORE_VOTES = {
    **dict.fromkeys(("true", "up", "thumbs up", "thumbs_up"), "up"),
    **dict.fromkeys(("false", "down", "thumbs down", "thumbs_down"), "down"),
}


def _score_answer_sql(kind: str) -> tuple[str, str]:
    """The answer in a stored score, and whether it holds one, in every shape a
    writer leaves: ``{"rating": 4}``, ``{"value": "4"}`` and a bare ``4``."""
    from tracer.utils.score_filter import SCORE_ANSWER_KEYS_BY_TYPE

    arms = "".join(
        f"JSONHas(value, {name}), JSONExtractRaw(value, {name}), "
        for name in map(text_literal, SCORE_ANSWER_KEYS_BY_TYPE[kind])
    )
    held = f"if(JSONType(value) = 'Object', multiIf({arms}''), value)"
    item_text = f"JSONExtractString(concat('{{\"v\":', {held}, '}}'), 'v')"
    text = f"if(JSONType({held}) = 'String', {item_text}, '')"
    if kind == "number":
        item_number = f"JSONExtractFloat(concat('{{\"v\":', {held}, '}}'), 'v')"
        number = (
            f"if(JSONType({held}) IN {_SCORE_JSON_NUMBERS}, {item_number}, "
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
    elem_text = "JSONExtractString(concat('{\"v\":', x, '}'), 'v')"
    chosen = (
        f"arrayFilter(x -> trimBoth(x) != '', if(JSONType({held}) = 'Array', "
        f"arrayMap(x -> if(JSONType(x) = 'String', {elem_text}, x), "
        f"JSONExtractArrayRaw({held})), [{text}]))"
    )
    return chosen, f"length({chosen}) > 0"


def _score_value_sql(bound: _Bound, kind: str, op: str, raw: Any) -> str:
    """One stored score that meets a filter on its answer. Its answer is read as
    the lists show it, in every shape a writer leaves."""
    if kind == "score":
        return _score_parts_sql(bound, op, raw)
    if not isinstance(op, str):
        raise UnsupportedFilterShapeError("an annotation operation must be a text")
    kind = {"boolean": "thumbs", "array": "categorical"}.get(kind, kind)
    if kind not in {"number", "thumbs", "text", "categorical"}:
        raise UnsupportedFilterShapeError(f"unsupported annotation filter {kind!r}")
    answer, held = _score_answer_sql(kind)
    if op == "is_not_null":
        return held
    if kind in {"number", "text"}:
        matched = _answer_match(bound, answer, op, raw, kind)
        if op in _NEGATED:
            return f"({held} AND NOT ifNull(({matched}), false))"
        return f"({held} AND ({matched}))"
    values = list(raw) if isinstance(raw, (list, tuple)) else [raw]
    if not values:
        raise UnsupportedFilterShapeError("an annotation filter needs a value")
    if kind == "thumbs":
        votes = [_SCORE_VOTES.get(str(value).strip().lower()) for value in values]
        if None in votes or op not in {"equals", "not_equals", "in", "not_in"}:
            raise UnsupportedFilterShapeError("invalid annotation thumbs filter")
        word = "NOT IN" if op in _NEGATED else "IN"
        return f"({held} AND {answer} {word} {bound.texts(votes)})"
    if op not in {"equals", "in", "contains", "not_equals", "not_in", "not_contains"}:
        raise UnsupportedFilterShapeError("unsupported annotation choice operation")
    matched = f"arrayExists(x -> x IN {bound.texts(_choices(raw))}, {answer})"
    return f"({held} AND {'NOT ' if op in _NEGATED else ''}{matched})"


def _score_parts_sql(bound: _Bound, op: str, raw: Any) -> str:
    """One score that meets every part. The parts are of one row: "a 1 by this
    person" is not a 1 by somebody else and a 5 by them."""
    from tracer.utils.score_filter import parse_score_filter_value

    if op != "equals":
        raise UnsupportedFilterShapeError("unsupported annotation score operation")
    try:
        parts = parse_score_filter_value(raw)
        instants = {
            # Nanoseconds in an Int64 end in 2262; a later time is that one.
            name: max(-(2**63), min(to_ns(parts[name]), 2**63 - 1))
            for name in ("scored_from", "scored_to")
            if name in parts
        }
    except (ValueError, TypeError, OverflowError) as exc:
        # A list where a word belongs has no hash, and a time near year 1 or
        # 9999 can have no UTC form.
        raise UnsupportedFilterShapeError(f"invalid score filter: {exc}") from exc
    tests = [
        _score_value_sql(
            bound,
            condition["filter_type"],
            normalize_filter_op(condition["filter_op"]) or "equals",
            condition["filter_value"],
        )
        for condition in parts.get("answer", ())
    ]
    for name, sign in (("scored_from", ">="), ("scored_to", "<")):
        if name in instants:
            instant = bound.value(instants[name], "Int64")
            tests.append(f"{_eval_time_sql('created_at')} {sign} {instant}")
    tests.extend(
        f"{name} = {bound.value(str(parts[name]))}"
        for name in ("source_type", "score_source")
        if name in parts
    )
    if "annotator_id" in parts:
        annotator = parts["annotator_id"]
        tests.append(
            "ifNull(annotator_id, '') = ''"
            if annotator is None
            else f"annotator_id = {bound.value(str(annotator))}"
        )
    return f"({' AND '.join(tests)})" if tests else "1 = 1"


def _annotation_match(
    bound: _Bound, kind: str, op: str, value: Any
) -> tuple[str, str]:
    """``(the answer matches, there is an answer)`` over a stored score. The
    answer is JSON text: ``{"value": 4}``, ``{"rating": 4}``, ``{"value": "up"}``,
    ``{"text": "..."}`` or ``{"selected": ["a"]}``. The caller negates the match
    when ``op`` is negated."""
    stored = "ifNull(value, '')"
    asked, op = op, _NEGATED.get(op, op)
    if kind in _NUMBER_TYPES:
        key = f"if(JSONHas({stored}, 'rating'), 'rating', 'value')"
        answered = f"JSONType({stored}, {key}) IN ('Int64', 'UInt64', 'Double')"
        number = f"JSONExtractFloat({stored}, {key})"
        return _answer_match(bound, number, asked, value, "number"), answered
    if kind in _BOOLEAN_TYPES | {"thumbs"}:
        votes = {
            **dict.fromkeys(("true", "up", "thumbs up", "thumbs_up"), "up"),
            **dict.fromkeys(("false", "down", "thumbs down", "thumbs_down"), "down"),
        }
        wanted = [votes.get(str(one).strip().lower()) for one in _as_list(value)]
        if op not in {"equals", "in"} or not wanted or None in wanted:
            raise UnsupportedFilterShapeError("a thumbs filter needs up or down")
        vote = f"ifNull(JSONExtract({stored}, 'value', 'String'), '')"
        return f"indexOf({bound.texts(wanted)}, {vote}) > 0", f"{vote} IN ('up', 'down')"
    if kind in {"text", "string"}:
        written = f"ifNull(JSONExtract({stored}, 'text', 'String'), '')"
        return _answer_match(bound, written, asked, value, "text"), f"{written} != ''"
    if kind in {"array", "categorical"}:
        if op not in {"equals", "in", "contains"}:
            raise UnsupportedFilterShapeError("unsupported category operator")
        chosen = f"ifNull(JSONExtract({stored}, 'selected', 'Array(String)'), [])"
        wanted_labels = bound.texts(_choices(value))
        matched = f"arrayExists(label -> indexOf({wanted_labels}, label) > 0, {chosen})"
        return matched, f"notEmpty({chosen})"
    raise UnsupportedFilterShapeError("unsupported annotation filter")


# -- sessions ---------------------------------------------------------------------------------


_SESSION_NUMBERS = {
    "duration": "base.duration",
    "total_cost": "base.total_cost",
    "total_tokens": "base.total_tokens",
    "traces_count": "base.traces_count",
    "total_traces_count": "base.traces_count",
}
_SESSION_MESSAGES = frozenset({"first_message", "last_message"})
SESSION_SORTS: dict[str, str] = {
    "created_at": "base.session_start_us",
    "start_time": "base.session_start_us",
    "end_time": "base.session_end_us",
    **_SESSION_NUMBERS,
    **dict.fromkeys(SESSION_ID_COLUMNS, "base.k"),
    **{name: f"messages.{name}" for name in _SESSION_MESSAGES},
}


# A session's cost is unknown when a price in it is, and so is that of a bucket
# with such a session: the part that is known is not the total.
_UNKNOWN_COST: Final = "countIf(shown.total_cost IS NULL) > 0"
# Session chart -> its value over the sessions of one bucket. Of nothing, a count
# or a sum is 0 and a mean (``_SESSION_MEANS``) is unknown.
SESSION_SYSTEM_METRICS: dict[str, str] = {
    "latency": "avg(timed.latency)",
    "tokens": "sum(shown.total_tokens)",
    "total_tokens": "sum(shown.total_tokens)",
    "prompt_tokens": "sum(shown.input_tokens)",
    "input_tokens": "sum(shown.input_tokens)",
    "completion_tokens": "sum(shown.output_tokens)",
    "output_tokens": "sum(shown.output_tokens)",
    "cost": f"if({_UNKNOWN_COST}, NULL, avg(shown.total_cost))",
    "total_cost": f"if({_UNKNOWN_COST}, NULL, sum(shown.total_cost))",
    "traffic": "count()",
    "session_count": "count()",
    "error_rate": "countIf(shown.errors > 0) * 100 / count()",
    "avg_duration": "avg(shown.duration)",
    "avg_traces_per_session": "avg(shown.traces_count)",
    "total_traces_count": "sum(shown.traces_count)",
}
_SESSION_MEANS = frozenset(
    {"latency", "cost", "error_rate", "avg_duration", "avg_traces_per_session"}
)


def session_series_points(
    rows: Iterable[Mapping[str, Any]],
    metric: str,
    interval: str,
    window: RequestWindow,
) -> list[dict[str, Any]]:
    """``SessionPage.series`` as chart points, one for every bucket of the
    window."""
    interval = interval if interval in GRANULARITIES else "day"
    of_nothing = None if metric in _SESSION_MEANS else 0
    found = {int(row["bucket_ns"]): row for row in rows}
    points = []
    moment = _bucket_start(window.start, interval)
    while moment < window.end:
        row = found.get(to_ns(moment))
        value = row["value"] if row else of_nothing
        if value is None and metric != "total_cost":
            value = of_nothing
        points.append(
            {
                "timestamp": moment.isoformat(),
                "value": None if value is None else round(value, 9),
                "primary_traffic": int(row["traffic"]) if row else 0,
            }
        )
        moment = _next_bucket(moment, interval)
    return points


def _bucket_start(moment: datetime, interval: str) -> datetime:
    day = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    if interval == "minute":
        return moment.replace(second=0, microsecond=0)
    if interval == "hour":
        return moment.replace(minute=0, second=0, microsecond=0)
    if interval == "week":
        return day - timedelta(days=day.weekday())
    if interval == "month":
        return day.replace(day=1)
    if interval == "year":
        return day.replace(month=1, day=1)
    return day


def _next_bucket(moment: datetime, interval: str) -> datetime:
    if interval == "month":
        return (moment + timedelta(days=32)).replace(day=1)
    if interval == "year":
        return moment.replace(year=moment.year + 1)
    step = {
        "minute": timedelta(minutes=1),
        "hour": timedelta(hours=1),
        "week": timedelta(days=7),
    }
    return moment + step.get(interval, timedelta(days=1))


def canonical_session_id(value: Any) -> str:
    try:
        return str(uuid.UUID(str(value).strip()))
    except ValueError as exc:
        raise UnsupportedFilterShapeError(
            "Session ID filter values must be valid UUIDs."
        ) from exc


class SessionPage(_Page):
    """The session list of one or more projects.

    ``eval_configs`` maps an eval id to the project's own config ids and the
    output type (``""`` asks for every config of the projects), so an eval of
    another customer is never read.
    """

    RAW = "session_id"
    REMAP = SESSION_REMAP
    NEGATION_IS_ABSENCE = False
    EMPTY_IS_ANOTHER = True

    def __init__(
        self,
        *,
        sort_params: Sequence[Mapping[str, Any]] | None = None,
        page_number: int = 0,
        page_size: int = 30,
        **scope: Any,
    ) -> None:
        super().__init__(**scope)
        self.sort_params = [dict(item) for item in sort_params or ()]
        self.page_number = max(0, int(page_number))
        self.page_size = max(1, int(page_size))
        self.order_clause()  # refuses an unknown sort before any read

    @staticmethod
    def is_sortable_column(column: str | None) -> bool:
        return column in SESSION_SORTS

    def order_clause(self) -> str:
        """A total order, so numbered pages never overlap."""
        if not self.sort_params:
            return "base.session_start_us DESC, base.k DESC"
        parts: list[str] = []
        direction = "DESC"
        for item in self.sort_params:
            column = SESSION_SORTS.get(filter_column(item))
            if column is None:
                raise UnsupportedFilterShapeError("unsupported session sort column")
            direction = str(item.get("direction") or "desc").upper()
            if direction not in {"ASC", "DESC"}:
                raise UnsupportedFilterShapeError("unsupported sort direction")
            parts.append(f"{column} {direction} NULLS LAST")
        if not any(part.startswith("base.k ") for part in parts):
            parts.append(f"base.k {direction}")
        return ", ".join(parts)

    def _base(self, bound: _Bound, raw_ids: Sequence[str] | None = None) -> str:
        """One row per session: when it ran, what it used, how many traces.

        Core totals aggregate directly by ``session_id`` on TrajectDB's
        single-key Path 4.0 without reading shredded attributes; usage marks
        and repeating summary wrappers are adjusted in sparse delta CTEs, and
        merged sessions (``trace_session_id_remap``) run on a guarded path.
        """
        only = f" AND session_id IN {bound.texts(raw_ids)}" if raw_ids is not None else ""
        scope = f"{self._scope(bound)}{only}"
        single_project = len(self.project_ids) == 1
        if single_project:
            project_cte = ""
            project_join = ""
            project_cols = f"{bound.value(self.project_ids[0])} AS project_id, 1 AS project_count"
        else:
            project_cte = f""", by_project AS (
                SELECT ifNull(active_rmap.survivor, p.raw) AS k,
                    min(p.pid) AS project_id, uniqExact(p.pid) AS project_count
                FROM (
                    SELECT session_id AS raw, project_id AS pid
                    FROM spans WHERE {scope} GROUP BY raw, pid
                ) AS p LEFT JOIN active_rmap ON active_rmap.any_id = p.raw
                GROUP BY k
            )"""
            project_join = "LEFT JOIN by_project AS bp ON bp.k = core.k"
            project_cols = "bp.project_id AS project_id, bp.project_count AS project_count"
        deltas = _usage_delta_ctes(
            "session_id",
            scope,
            per_project=not single_project,
            include_priced=False,
            include_session_extras=True,
        )
        return f"""
            WITH rmap AS (
                SELECT any_id, survivor FROM ({self._map(SESSION_REMAP)}) AS rm
            ), base_raw AS (
                SELECT session_id AS k,
                    min(start_ns) AS first_ns, max(start_ns) AS last_start,
                    max(end_ns) AS last_end, uniqExact(trace_id) AS traces_count,
                    count() AS spans_count, sum(cost_usd) AS raw_cost,
                    sum(total_tokens) AS raw_tokens, sum(input_tokens) AS raw_input,
                    sum(output_tokens) AS raw_output,
                    countIf(status = 'ERROR') AS errors,
                    countIf(kind = 'LLM') AS raw_model_calls
                FROM spans WHERE {scope} GROUP BY k
            ), active_rmap AS (
                SELECT any_id, survivor FROM rmap
                WHERE any_id IN (SELECT k FROM base_raw)
            ), merged_core AS (
                SELECT k,
                    min(first_ns) AS first_ns, max(last_start) AS last_start,
                    max(last_end) AS last_end, count() AS traces_count,
                    sum(spans_count) AS spans_count, sum(raw_cost) AS raw_cost,
                    sum(raw_tokens) AS raw_tokens, sum(raw_input) AS raw_input,
                    sum(raw_output) AS raw_output, sum(errors) AS errors,
                    sum(raw_model_calls) AS raw_model_calls
                FROM (
                    SELECT active_rmap.survivor AS k, m.tid AS tid,
                        min(m.first_ns) AS first_ns, max(m.last_start) AS last_start,
                        max(m.last_end) AS last_end, sum(m.spans_count) AS spans_count,
                        sum(m.raw_cost) AS raw_cost, sum(m.raw_tokens) AS raw_tokens,
                        sum(m.raw_input) AS raw_input, sum(m.raw_output) AS raw_output,
                        sum(m.errors) AS errors, sum(m.raw_model_calls) AS raw_model_calls
                    FROM (
                        SELECT session_id AS raw, trace_id AS tid,
                            min(start_ns) AS first_ns, max(start_ns) AS last_start,
                            max(end_ns) AS last_end, count() AS spans_count,
                            sum(cost_usd) AS raw_cost, sum(total_tokens) AS raw_tokens,
                            sum(input_tokens) AS raw_input, sum(output_tokens) AS raw_output,
                            countIf(status = 'ERROR') AS errors,
                            countIf(kind = 'LLM') AS raw_model_calls
                        FROM spans
                        WHERE (SELECT count() FROM active_rmap) > 0 AND {scope}
                          AND session_id IN (SELECT any_id FROM active_rmap)
                        GROUP BY raw, tid
                    ) AS m INNER JOIN active_rmap ON active_rmap.any_id = m.raw
                    GROUP BY k, tid
                ) AS mbt GROUP BY k
            ), core AS (
                SELECT * FROM base_raw
                WHERE (SELECT count() FROM active_rmap) = 0 OR k NOT IN (SELECT any_id FROM active_rmap)
                UNION ALL
                SELECT * FROM merged_core
            ){project_cte}, {deltas}
            SELECT core.k AS k, {project_cols},
                core.raw_input + ifNull(d.d_input, 0) AS input_tokens,
                core.raw_output + ifNull(d.d_output, 0) AS output_tokens,
                core.errors AS errors,
                {_ns_to_us("core.first_ns")} AS session_start_us,
                {_ns_to_us("greatest(ifNull(core.last_end, core.last_start), core.last_start)")}
                    AS session_end_us,
                (greatest(ifNull(core.last_end, core.last_start), core.last_start) - core.first_ns)
                    / 1000000000 AS duration,
                if(ifNull(d.d_unpriced, 0) > 0, NULL,
                    round(core.raw_cost + ifNull(d.d_cost, 0), 12)) AS total_cost,
                core.raw_tokens + ifNull(d.d_tokens, 0) AS total_tokens,
                core.traces_count AS traces_count, core.spans_count AS spans_count,
                ifNull(d.d_source_summaries, 0) AS source_summaries,
                core.raw_model_calls + ifNull(d.d_model_calls, 0) AS observed_request_count
            FROM core
            {project_join}
            LEFT JOIN usage_delta AS d ON d.k = core.k
        """  # noqa: S608

    def _light_base(
        self,
        bound: _Bound,
        *,
        need_end: bool = False,
        need_errors: bool = False,
        need_traces: bool = False,
        need_projects: bool = False,
    ) -> str:
        """Minimal Path 4.0 session base for ``series`` and ``count`` when no
        usage columns are needed."""
        scope = self._scope(bound)
        raw_cols = ["min(start_ns) AS first_ns", "count() AS spans_count"]
        reagg_cols = ["min(b.first_ns) AS first_ns", "sum(b.spans_count) AS spans_count"]
        out_cols = [
            "core.k AS k",
            f"{_ns_to_us('core.first_ns')} AS session_start_us",
            "core.spans_count AS spans_count",
        ]
        if need_end:
            raw_cols += ["max(start_ns) AS last_start", "max(end_ns) AS last_end"]
            reagg_cols += ["max(b.last_start) AS last_start", "max(b.last_end) AS last_end"]
            last_ns = "greatest(ifNull(core.last_end, core.last_start), core.last_start)"
            out_cols += [
                f"{_ns_to_us(last_ns)} AS session_end_us",
                f"({last_ns} - core.first_ns) / 1000000000 AS duration",
            ]
        if need_errors:
            raw_cols.append("countIf(status = 'ERROR') AS errors")
            reagg_cols.append("sum(b.errors) AS errors")
            out_cols.append("core.errors AS errors")
        if need_traces:
            raw_cols.append("uniqExact(trace_id) AS traces_count")
            out_cols.append("core.traces_count AS traces_count")
            m_raw = ["min(start_ns) AS first_ns", "count() AS spans_count"]
            m_mid = ["min(m.first_ns) AS first_ns", "sum(m.spans_count) AS spans_count"]
            m_out = [
                "min(first_ns) AS first_ns",
                "sum(spans_count) AS spans_count",
            ]
            if need_end:
                m_raw += ["max(start_ns) AS last_start", "max(end_ns) AS last_end"]
                m_mid += ["max(m.last_start) AS last_start", "max(m.last_end) AS last_end"]
                m_out += ["max(last_start) AS last_start", "max(last_end) AS last_end"]
            if need_errors:
                m_raw.append("countIf(status = 'ERROR') AS errors")
                m_mid.append("sum(m.errors) AS errors")
                m_out.append("sum(errors) AS errors")
            m_out.append("count() AS traces_count")
            merged_cte = f"""merged_core AS (
                SELECT k, {", ".join(m_out)} FROM (
                    SELECT active_rmap.survivor AS k, m.tid AS tid, {", ".join(m_mid)}
                    FROM (
                        SELECT session_id AS raw, trace_id AS tid, {", ".join(m_raw)}
                        FROM spans
                        WHERE (SELECT count() FROM active_rmap) > 0 AND {scope}
                          AND session_id IN (SELECT any_id FROM active_rmap)
                        GROUP BY raw, tid
                    ) AS m INNER JOIN active_rmap ON active_rmap.any_id = m.raw
                    GROUP BY k, tid
                ) AS mbt GROUP BY k
            )"""
        else:
            merged_cte = f"""merged_core AS (
                SELECT active_rmap.survivor AS k, {", ".join(reagg_cols)}
                FROM base_raw AS b INNER JOIN active_rmap ON active_rmap.any_id = b.k
                WHERE (SELECT count() FROM active_rmap) > 0
                GROUP BY k
            )"""
        project_cte = ""
        project_join = ""
        if need_projects:
            if len(self.project_ids) == 1:
                out_cols += [
                    f"{bound.value(self.project_ids[0])} AS project_id",
                    "1 AS project_count",
                ]
            else:
                project_cte = f""", by_project AS (
                    SELECT ifNull(active_rmap.survivor, p.raw) AS k,
                        min(p.pid) AS project_id, uniqExact(p.pid) AS project_count
                    FROM (
                        SELECT session_id AS raw, project_id AS pid
                        FROM spans WHERE {scope} GROUP BY raw, pid
                    ) AS p LEFT JOIN active_rmap ON active_rmap.any_id = p.raw
                    GROUP BY k
                )"""
                project_join = "LEFT JOIN by_project AS bp ON bp.k = core.k"
                out_cols += [
                    "bp.project_id AS project_id",
                    "bp.project_count AS project_count",
                ]
        return f"""
            WITH rmap AS (
                SELECT any_id, survivor FROM ({self._map(SESSION_REMAP)}) AS rm
            ), base_raw AS (
                SELECT session_id AS k, {", ".join(raw_cols)}
                FROM spans WHERE {scope} GROUP BY k
            ), active_rmap AS (
                SELECT any_id, survivor FROM rmap
                WHERE any_id IN (SELECT k FROM base_raw)
            ), {merged_cte}, core AS (
                SELECT * FROM base_raw
                WHERE (SELECT count() FROM active_rmap) = 0 OR k NOT IN (SELECT any_id FROM active_rmap)
                UNION ALL
                SELECT * FROM merged_core
            ){project_cte}
            SELECT {", ".join(out_cols)}
            FROM core {project_join}
        """  # noqa: S608

    def _messages(self, bound: _Bound, raw_ids: Sequence[str] | None = None) -> str:
        """First and last message: the input of the first (last) trace's root,
        or of its first model call when the root has none."""
        only = f" AND session_id IN {bound.texts(raw_ids)}" if raw_ids is not None else ""
        inner = (
            "SELECT session_id AS raw, trace_id AS tid, min(start_ns) AS st, "  # noqa: S608
            f"argMinIf(input, (start_ns, span_id), {ROOT_SQL}) AS root_input, "
            "argMinIf(input, (start_ns, span_id), kind = 'LLM' AND ifNull(input, '') != '') "
            f"AS call_input FROM spans WHERE {self._scope(bound)}{only} GROUP BY raw, tid"
        )
        said = "if(ifNull(x.root_input, '') != '', x.root_input, ifNull(x.call_input, ''))"
        return self._merged(
            inner,
            f"argMin({said}, (x.st, x.tid)) AS first_message, "
            f"argMax({said}, (x.st, x.tid)) AS last_message",
        )

    def _matching(
        self,
        bound: _Bound,
        *,
        base_sql: str | None = None,
        include_sort: bool = True,
    ) -> str:
        """``FROM ... WHERE ...`` of the sessions that meet every filter."""
        conditions: list[str] = []
        joins: list[str] = []
        leaves: list[tuple[int, Mapping[str, Any]]] = []
        needs_messages = include_sort and any(
            filter_column(item) in _SESSION_MESSAGES for item in self.sort_params
        )
        for index, item in enumerate(self.filters):
            column, config = filter_column(item), filter_config(item)
            if is_time_filter(item):
                continue
            if filter_col_type(item) in _NON_NATIVE_TYPES or self._is_custom_attribute(item):
                leaves.append((index, item))
            elif column in SESSION_ID_COLUMNS:
                conditions.append(self._session_ids(bound, config))
            elif column in END_USER_COLUMNS:
                relation, test = self._users(bound, config)
                joins.append(
                    f"LEFT JOIN ({relation}) AS users{index} ON users{index}.k = base.k"
                )
                conditions.append(f"users{index}.k {test}")
            elif column in _SESSION_NUMBERS:
                conditions.append(
                    computed_condition(bound, _SESSION_NUMBERS[column], config, kind="number")
                )
            elif column == "end_time":
                conditions.append(
                    computed_condition(bound, "base.session_end_us", config, kind="time")
                )
            elif column in _SESSION_MESSAGES:
                needs_messages = True
                conditions.append(
                    computed_condition(bound, f"messages.{column}", config, kind="text")
                )
            else:
                leaves.append((index, item))
        leaf_joins, leaf_conditions = self._leaf_joins(bound, leaves)
        if needs_messages:
            joins.append(
                f"LEFT JOIN ({self._messages(bound)}) AS messages ON messages.k = base.k"
            )
        where = " AND ".join([*conditions, *leaf_conditions]) or "1 = 1"
        base = self._base(bound) if base_sql is None else base_sql
        return (
            f"FROM ({base}) AS base "  # noqa: S608
            f"{' '.join([*joins, *leaf_joins])} WHERE {where}"
        )

    def _filter_base_needs(self) -> tuple[bool, bool, bool]:
        """``(need_usage, need_end, need_traces)`` required by ``self.filters``."""
        need_usage = False
        need_end = False
        need_traces = False
        for item in self.filters:
            if (
                is_time_filter(item)
                or filter_col_type(item) in _NON_NATIVE_TYPES
                or self._is_custom_attribute(item)
            ):
                continue
            column = filter_column(item)
            if column in {"total_cost", "total_tokens"}:
                need_usage = True
            elif column in {"duration", "end_time"}:
                need_end = True
            elif column in {"traces_count", "total_traces_count"}:
                need_traces = True
        return need_usage, need_end, need_traces

    def _session_ids(self, bound: _Bound, config: Mapping[str, Any]) -> str:
        """The sessions of a session filter, each named by any of its ids."""
        op = _filter_op(config)
        if op in {"is_null", "is_not_null"}:
            return "0 = 1" if op == "is_null" else "1 = 1"
        ids = [canonical_session_id(one) for one in _as_list(_filter_value(config))]
        negated = op in {"not_equals", "not_in"}
        if op not in {"equals", "in", "not_equals", "not_in"}:
            raise UnsupportedFilterShapeError("unsupported session id operator")
        if not ids:
            return "1 = 1" if negated else "0 = 1"
        same = f"base.k IN {self._survivors(bound, SESSION_REMAP, ids)}"
        return f"NOT ({same})" if negated else same

    def _users(self, bound: _Bound, config: Mapping[str, Any]) -> tuple[str, str]:
        """The sessions of a user filter, whose values are end-user ids: any id
        of a merged user names that user."""
        op = _filter_op(config)
        known = f"user_id != '' AND user_id != '{NIL_UUID}'"
        if op in {"is_null", "is_not_null"}:
            test = "IS NULL" if op == "is_null" else "IS NOT NULL"
            return self._spans_with(bound, known), test
        if op not in {"equals", "in", "not_equals", "not_in"}:
            raise UnsupportedFilterShapeError("unsupported user operator")
        asked = self._survivors(bound, USER_REMAP, _as_list(_filter_value(config)))
        test = f"ifNull(merged.survivor, pairs.uid) IN {asked}"
        if op in {"not_equals", "not_in"}:
            test = f"NOT ({test})"
        inner = f"""
            SELECT pairs.raw AS raw FROM (
                SELECT session_id AS raw, user_id AS uid FROM spans
                WHERE {self._scope(bound)} AND {known} GROUP BY raw, uid
            ) AS pairs
            LEFT JOIN ({self._map(USER_REMAP)}) AS merged ON merged.any_id = pairs.uid
            WHERE {test} GROUP BY raw
        """  # noqa: S608
        return self._merged(inner, "count() AS n"), "IS NOT NULL"

    # -- the chart ----------------------------------------------------------------------

    def series(self, metric: str, interval: str) -> Statement:
        """``bucket_ns``, ``value`` and ``traffic`` (how many sessions) by when
        the session started. The sessions are those of the list with these
        filters, so a chart and the list beside it agree."""
        value = SESSION_SYSTEM_METRICS[metric]
        bound = self._start()
        need_usage, need_end, need_traces = self._filter_base_needs()
        need_errors = metric == "error_rate"
        if metric in {
            "tokens", "total_tokens", "prompt_tokens", "input_tokens",
            "completion_tokens", "output_tokens", "cost", "total_cost",
        }:
            need_usage = True
        elif metric == "avg_duration":
            need_end = True
        elif metric in {"avg_traces_per_session", "total_traces_count"}:
            need_traces = True
        base_sql = (
            None
            if need_usage
            else self._light_base(
                bound,
                need_end=need_end,
                need_errors=need_errors,
                need_traces=need_traces,
            )
        )
        matching = self._matching(bound, base_sql=base_sql, include_sort=False)
        shown_cols = ["base.k AS k", "base.session_start_us AS session_start_us"]
        if metric == "avg_duration":
            shown_cols.append("base.duration AS duration")
        elif metric == "error_rate":
            shown_cols.append("base.errors AS errors")
        elif metric in {"avg_traces_per_session", "total_traces_count"}:
            shown_cols.append("base.traces_count AS traces_count")
        elif metric in {"tokens", "total_tokens"}:
            shown_cols.append("base.total_tokens AS total_tokens")
        elif metric in {"prompt_tokens", "input_tokens"}:
            shown_cols.append("base.input_tokens AS input_tokens")
        elif metric in {"completion_tokens", "output_tokens"}:
            shown_cols.append("base.output_tokens AS output_tokens")
        elif metric in {"cost", "total_cost"}:
            shown_cols.append("base.total_cost AS total_cost")
        join = ""
        if metric == "latency":
            timed = f"""
                WITH rmap AS (
                    SELECT any_id, survivor FROM ({self._map(SESSION_REMAP)}) AS rm
                ), of_roots AS (
                    {self._roots(bound)}
                ), active_rmap AS (
                    SELECT any_id, survivor FROM rmap
                    WHERE any_id IN (SELECT raw FROM of_roots)
                )
                SELECT k, sum(took) / nullIf(sum(n), 0) AS latency FROM (
                    SELECT raw AS k, n, took FROM of_roots
                    WHERE (SELECT count() FROM active_rmap) = 0
                    UNION ALL
                    SELECT ifNull(active_rmap.survivor, r.raw) AS k, r.n AS n, r.took AS took
                    FROM of_roots AS r LEFT JOIN active_rmap ON active_rmap.any_id = r.raw
                    WHERE (SELECT count() FROM active_rmap) > 0
                ) AS rr GROUP BY k
            """  # noqa: S608
            join = f"LEFT JOIN ({timed}) AS timed ON timed.k = shown.k"
        bucket = bucket_sql(interval, "shown.session_start_us * 1000")
        sql = f"""
            SELECT {bucket} AS bucket_ns, {value} AS value, count() AS traffic
            FROM (
                SELECT {", ".join(shown_cols)}
                {matching}
            ) AS shown {join}
            GROUP BY bucket_ns ORDER BY bucket_ns
        """  # noqa: S608
        return Statement(sql, bound.params)

    # -- statements ---------------------------------------------------------------------

    def page(
        self,
        *,
        before: tuple[datetime, str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Statement:
        """The page's sessions in order, with everything a row shows but its
        messages and attributes. ``total_count`` counts the rows that match,
        below ``before`` when it is given. ``before`` needs the default order."""
        bound = self._start()
        matching = self._matching(bound)
        if before is not None:
            if self.sort_params:
                raise ValueError("a cursor page has the default order")
            moment = bound.value(to_ns(before[0]) // 1000)
            matching += (
                f" AND (base.session_start_us < {moment} OR (base.session_start_us = "
                f"{moment} AND base.k < {bound.value(before[1], 'String')}))"
            )
        if limit is None:
            limit = self.page_size
        if offset is None:
            offset = 0 if before is not None else self.page_number * self.page_size
        sql = f"""
            SELECT base.k AS session_id, base.project_id AS project_id,
                base.project_count AS project_count,
                base.session_start_us AS session_start_us,
                base.session_end_us AS session_end_us, base.duration AS duration,
                base.total_cost AS total_cost, base.total_tokens AS total_tokens,
                base.traces_count AS traces_count,
                base.source_summaries AS source_summary_present,
                base.observed_request_count AS observed_request_count,
                count() OVER () AS total_count
            {matching}
            ORDER BY {self.order_clause()}
            LIMIT {bound.value(int(limit))} OFFSET {bound.value(int(offset))}
        """  # noqa: S608
        return Statement(sql, bound.params)

    def count(self) -> Statement:
        bound = self._start()
        need_usage, need_end, need_traces = self._filter_base_needs()
        base_sql = (
            None
            if need_usage
            else self._light_base(
                bound,
                need_end=need_end,
                need_traces=need_traces,
                need_projects=True,
            )
        )
        matching = self._matching(bound, base_sql=base_sql, include_sort=False)
        sql = (
            "SELECT count() AS total, max(base.project_count) AS max_project_count "  # noqa: S608
            f"{matching}"
        )
        return Statement(sql, bound.params)

    def neighbours(self, session_id: str) -> Statement:
        """``previous_id`` and ``next_id`` of a session in this list; no row when
        the list does not have it."""
        bound = self._start()
        matching = self._matching(bound)
        order = self.order_clause()
        sql = f"""
            SELECT previous_id, next_id FROM (
                SELECT base.k AS k, lag(base.k, 1) OVER (ORDER BY {order}) AS previous_id,
                    lead(base.k, 1) OVER (ORDER BY {order}) AS next_id
                {matching}
            ) AS ordered
            WHERE k = {bound.value(session_id, "String")}
        """  # noqa: S608
        return Statement(sql, bound.params)

    def messages(self, raw_ids: Sequence[str]) -> Statement:
        bound = self._start()
        relation = self._messages(bound, raw_ids)
        return Statement(
            f"SELECT k AS session_id, first_message, last_message FROM ({relation}) AS m",  # noqa: S608
            bound.params,
        )

    def root_attributes(self, raw_ids: Sequence[str]) -> Statement:
        """The attributes of every root of the page's sessions."""
        bound = self._start()
        sql = f"""
            SELECT ifNull(ids.survivor, x.raw) AS session_id, x.attributes AS attributes,
                x.attributes_extra AS attributes_extra, x.resource_attrs AS resource_attrs
            FROM (
                SELECT session_id AS raw, start_ns, span_id, attributes, attributes_extra,
                    resource_attrs
                FROM spans WHERE {self._scope(bound)}
                  AND session_id IN {bound.texts(raw_ids)} AND {ROOT_SQL}
            ) AS x
            LEFT JOIN ({self._map(SESSION_REMAP)}) AS ids ON ids.any_id = x.raw
            ORDER BY session_id, x.start_ns, x.span_id
        """  # noqa: S608
        return Statement(sql, bound.params)

    def member_attributes(self, raw_ids: Sequence[str], keys: Sequence[str]) -> Statement:
        """For each asked key, the value of the session's newest live span that
        has it, as JSON (``value_<number of the key>``), and whether the
        resource of such a span may name a simulation."""
        bound = self._start()
        inner_columns, columns = [], []
        for number, key in enumerate(keys):
            name = bound.value(key, "String")
            value = (
                f"if(attributes[{name}] IS NOT NULL, toJSONString(attributes[{name}]), "
                f"JSONExtractRaw(ifNull(attributes_extra, ''), {name}))"
            )
            has = f"ifNull({value}, '') NOT IN ('', 'null')"
            inner_columns += [
                f"argMaxIf({value}, (start_ns, span_id), {has}) AS value_{number}",
                f"maxIf(start_ns, {has}) AS at_{number}",
            ]
            columns.append(
                f"argMaxIf(x.value_{number}, x.at_{number}, "
                f"ifNull(x.value_{number}, '') != '') AS value_{number}"
            )
        marks = bound.texts(_simulation_words())
        inner = (
            f"SELECT session_id AS raw, {', '.join(inner_columns)}, "  # noqa: S608
            f"max(multiSearchAny(ifNull(resource_attrs, ''), {marks})) AS marked "
            f"FROM spans WHERE {self._scope(bound)} "
            f"AND session_id IN {bound.texts(raw_ids)} GROUP BY raw"
        )
        merged = self._merged(inner, f"{', '.join(columns)}, max(x.marked) AS marked")
        listed = ", ".join(f"value_{number}" for number in range(len(keys)))
        return Statement(
            f"SELECT k AS session_id, {listed}, marked FROM ({merged}) AS m",  # noqa: S608
            bound.params,
        )

    def newest_users(self, raw_ids: Sequence[str]) -> Statement:
        """The end user of each session's newest span that has one."""
        bound = self._start()
        inner = (
            "SELECT session_id AS raw, user_id AS uid, max(start_ns) AS at FROM spans "  # noqa: S608
            f"WHERE {self._scope(bound)} AND session_id IN {bound.texts(raw_ids)} "
            f"AND user_id != '' AND user_id != '{NIL_UUID}' GROUP BY raw, uid"
        )
        merged = self._merged(inner, "argMax(x.uid, (x.at, x.uid)) AS end_user_id")
        return Statement(
            f"SELECT k AS session_id, end_user_id FROM ({merged}) AS m",  # noqa: S608
            bound.params,
        )

    def message_values(
        self, position: str, *, search: str = "", limit: int, offset: int = 0
    ) -> Statement:
        """Distinct first (or last) messages of the sessions, newest session
        first, each with one session that has it."""
        if position not in {"first", "last"}:
            raise ValueError("position is first or last")
        bound = self._start()
        column = f"messages.{position}_message"
        found = (
            f" AND {_text_match(bound, column, 'contains', search)}" if search else ""
        )
        sql = f"""
            SELECT {column} AS val, max(base.session_start_us) AS newest,
                argMax(base.k, (base.session_start_us, base.k)) AS session_id
            FROM ({self._base(bound)}) AS base
            INNER JOIN ({self._messages(bound)}) AS messages ON messages.k = base.k
            WHERE {column} != ''{found}
            GROUP BY val ORDER BY newest DESC, val
            LIMIT {bound.value(int(limit))} OFFSET {bound.value(int(offset))}
        """  # noqa: S608
        return Statement(sql, bound.params)


def root_attribute_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """``SessionPage.root_attributes`` as the page folds them: the sender's own
    attributes merged into one object, and whether the resource may name a
    simulation."""
    words = _simulation_words()
    out = []
    for row in rows:
        resource = str(row.get("resource_attrs") or "")
        typed = typed_attributes(row.get("attributes"), resource_attrs=resource)
        merged = merge_span_attributes(
            typed.strings,
            typed.numbers,
            typed.booleans,
            row.get("attributes_extra") or "{}",
        )
        out.append(
            {
                "session_id": str(row["session_id"]),
                "span_attributes_raw": merged,
                "has_resource_mark": any(word in resource for word in words),
            }
        )
    return out


def _simulation_words() -> tuple[str, ...]:
    """Words of which one is in every text that links a span to a simulation
    (what the evidence read of the page looks for too)."""
    from tracer.services.trajectdb.query_builders.session_trace_evidence import _WORDS

    return tuple(_WORDS)


# -- one session --------------------------------------------------------------------------------


def _session_scope(bound: _Bound, project_id: str, raw_ids: Sequence[str]) -> str:
    ids = [str(value) for value in raw_ids if value]
    if not project_id or not ids:
        raise ValueError("a session read needs a project and a session")
    return (
        f"project_id = {bound.value(str(project_id))} AND is_deleted = 0 "
        f"AND session_id IN {bound.texts(ids)}"
    )


def session_totals(project_id: str, raw_ids: Sequence[str]) -> Statement:
    """What the whole session is and used; one row, with ``total_traces = 0``
    for a session without spans."""
    bound = _Bound()
    scope = _session_scope(bound, project_id, raw_ids)
    sql = f"""
        SELECT {_ns_to_us("min(x.st)")} AS session_start_us,
            {_ns_to_us("greatest(max(ifNull(x.en, x.st)), max(x.st))")} AS session_end_us,
            if({_usage_sum("unpriced")} > 0, NULL, {_usage_sum("cost")}) AS total_cost,
            {_usage_sum("tokens")} AS total_tokens, count() AS total_traces,
            sum(x.source_summaries) AS source_summary_present,
            sum(x.model_calls) AS observed_request_count
        FROM (
            SELECT trace_id AS tid, min(start_ns) AS st, max(end_ns) AS en,
                {_usage_columns()}
            FROM spans WHERE {scope} GROUP BY tid
        ) AS x
    """  # noqa: S608
    return Statement(sql, bound.params)


def session_newest_user(project_id: str, raw_ids: Sequence[str]) -> Statement:
    bound = _Bound()
    scope = _session_scope(bound, project_id, raw_ids)
    sql = (
        "SELECT user_id AS end_user_id, max(start_ns) AS at FROM spans "  # noqa: S608
        f"WHERE {scope} AND user_id != '' AND user_id != '{NIL_UUID}' "
        "GROUP BY end_user_id ORDER BY at DESC, end_user_id LIMIT 1"
    )
    return Statement(sql, bound.params)


def session_traces(
    project_id: str, raw_ids: Sequence[str], *, limit: int, offset: int
) -> Statement:
    """A page of the session's traces, oldest first, without their words."""
    bound = _Bound()
    scope = _session_scope(bound, project_id, raw_ids)
    sql = f"""
        SELECT x.tid AS trace_id, {_ns_to_us("x.st")} AS trace_min_start_time_us,
            if({_usage_sum("unpriced")} > 0, NULL, {_usage_sum("cost")}) AS total_cost,
            {_usage_sum("tokens")} AS total_tokens,
            {_usage_sum("input_tokens")} AS input_tokens,
            {_usage_sum("output_tokens")} AS output_tokens,
            sum(x.tools) AS tool_count, sum(x.failed) AS failed_tool_count
        FROM (
            SELECT trace_id AS tid, min(start_ns) AS st, {_usage_columns()},
                countIf(kind = 'TOOL') AS tools,
                countIf(kind = 'TOOL' AND status = 'ERROR') AS failed
            FROM spans WHERE {scope} GROUP BY tid
        ) AS x
        GROUP BY x.tid, x.st
        ORDER BY x.st, x.tid
        LIMIT {bound.value(int(limit))} OFFSET {bound.value(int(offset))}
    """  # noqa: S608
    return Statement(sql, bound.params)


def session_trace_words(
    project_id: str, raw_ids: Sequence[str], trace_ids: Sequence[str]
) -> Statement:
    """The words of these traces and how their roots ran.

    They come from the root (or the first span, when no root is a member). When
    that span has neither input nor output, the first model call with an input
    and the last one with an output are the trace's.
    """
    bound = _Bound()
    scope = _session_scope(bound, project_id, raw_ids)
    order = f"(if({ROOT_SQL}, 0, 1), start_ns, span_id)"
    sql = f"""
        SELECT tid AS trace_id,
            if(root_input != '' OR root_output != '' OR call_input = '',
                root_input, call_input) AS input,
            if(root_input != '' OR root_output != '' OR call_output = '',
                root_output, call_output) AS output,
            root_latency_ms, run_failed, failed_tools
        FROM (
            SELECT trace_id AS tid,
                ifNull(argMin(ifNull(input, ''), {order}), '') AS root_input,
                ifNull(argMin(ifNull(output, ''), {order}), '') AS root_output,
                ifNull(argMinIf(input, (start_ns, span_id),
                    kind = 'LLM' AND ifNull(input, '') != ''), '') AS call_input,
                ifNull(argMaxIf(output, (start_ns, span_id),
                    kind = 'LLM' AND ifNull(output, '') != ''), '') AS call_output,
                minIf(duration_ms, {ROOT_SQL}) AS root_latency_ms,
                countIf({ROOT_SQL} AND status = 'ERROR') AS run_failed,
                arraySlice(arraySort(groupUniqArrayIf(name,
                    kind = 'TOOL' AND status = 'ERROR' AND name != '')),
                    1, {FAILED_TOOL_NAMES}) AS failed_tools
            FROM spans WHERE {scope} AND trace_id IN {bound.texts(trace_ids)}
            GROUP BY tid
        ) AS words
    """  # noqa: S608
    return Statement(sql, bound.params)


# -- evals of a session ----------------------------------------------------------------------------


def session_eval_count(session_ids: Sequence[str], config_ids: Sequence[str]) -> Statement:
    """How many eval results the session itself has. The eval table knows no
    project, so the caller names the configs of the session's own project."""
    bound = _Bound()
    return Statement(
        f"SELECT count() AS cnt FROM {EVAL_TABLE} "  # noqa: S608
        f"WHERE {_session_evals(bound, session_ids, config_ids)}",
        bound.params,
    )


def _session_evals(
    bound: _Bound, session_ids: Sequence[str], config_ids: Sequence[str]
) -> str:
    return (
        f"{EVAL_LIVE_PREDICATE} AND target_type = 'session' "
        f"AND trace_session_id IN {bound.texts(session_ids)} "
        f"AND custom_eval_config_id IN {bound.texts(config_ids)}"
    )


def session_eval_rows(
    session_ids: Sequence[str], config_ids: Sequence[str], *, limit: int, offset: int
) -> Statement:
    bound = _Bound()
    created = "toUnixTimestamp64Micro(parseDateTime64BestEffortOrNull(created_at, 6))"
    sql = f"""
        SELECT id, custom_eval_config_id, output_bool, output_float, output_str,
            output_str_list, error, error_message, eval_explanation, status,
            skipped_reason, results_explanation, target_type, {created} AS created_at_us
        FROM {EVAL_TABLE}
        WHERE {_session_evals(bound, session_ids, config_ids)}
        ORDER BY created_at_us DESC, id DESC
        LIMIT {bound.value(int(limit))} OFFSET {bound.value(int(offset))}
    """  # noqa: S608
    return Statement(sql, bound.params)


def trace_eval_scores(trace_ids: Sequence[str], config_ids: Sequence[str]) -> Statement:
    """Per trace and eval config: mean score and pass rate in percent over the
    completed results, their choice lists, and how many are in each other state."""
    bound = _Bound()
    done = EVAL_COMPLETED_PREDICATE
    failed = "(ifNull(error, false) OR ifNull(status, '') = 'errored' OR ifNull(output_str, '') = 'ERROR')"
    states = ", ".join(
        f"countIf(ifNull(status, '') = '{state}') AS {state}_count"
        for state in ("pending", "running", "skipped")
    )
    sql = f"""
        SELECT trace_id, custom_eval_config_id AS config_id,
            round(avgIf(output_float, {done}) * 100, 2) AS float_score,
            round(100 * countIf(output_bool = true AND {done})
                / nullIf(countIf(output_bool IS NOT NULL AND {done}), 0), 2) AS bool_score,
            countIf(output_float IS NOT NULL AND {done}) AS float_count,
            countIf(output_bool IS NOT NULL AND {done}) AS bool_count,
            groupArrayIf(ifNull(output_str_list, '[]'), {done}) AS str_lists,
            countIf({failed}) AS error_count, {states},
            anyIf(skipped_reason, ifNull(status, '') = 'skipped'
                AND ifNull(skipped_reason, '') != '') AS skipped_reason
        FROM {EVAL_TABLE}
        WHERE {EVAL_LIVE_PREDICATE} AND trace_id IN {bound.texts(trace_ids)}
          AND custom_eval_config_id IN {bound.texts(config_ids)}
        GROUP BY trace_id, config_id
    """  # noqa: S608
    return Statement(sql, bound.params)


# -- values for the filter picker --------------------------------------------------------------------


def session_name_values(
    project_id: str, *, search: str = "", limit: int, offset: int = 0
) -> Statement:
    """``val`` (the session's surviving id) and ``label`` (the sender's name)."""
    bound = _Bound()
    bound.params["projects"] = [str(project_id)]
    found = ""
    if search:
        found = (
            f" AND ({_text_match(bound, 'external_session_id', 'contains', search)}"
            f" OR {_text_match(bound, 'trace_session_id', 'contains', search)})"
        )
    remap = survivor_map_sql(SESSION_REMAP, "{projects:Array(String)}")
    sql = f"""
        SELECT ifNull(ids.survivor, named.sid) AS val, max(named.name) AS label
        FROM (
            SELECT trace_session_id AS sid, external_session_id AS name
            FROM curated_trace_sessions
            WHERE project_id IN {{projects:Array(String)}} AND is_deleted = 0{found}
        ) AS named
        LEFT JOIN ({remap}) AS ids ON ids.any_id = named.sid
        GROUP BY val HAVING val != '{NIL_UUID}'
        ORDER BY label, val
        LIMIT {bound.value(int(limit))} OFFSET {bound.value(int(offset))}
    """  # noqa: S608
    return Statement(sql, bound.params)


def user_name_values(
    project_id: str, *, search: str = "", limit: int, offset: int = 0
) -> Statement:
    bound = _Bound()
    project = bound.value(str(project_id))
    found = f" AND {_text_match(bound, 'user_id', 'contains', search)}" if search else ""
    sql = f"""
        SELECT DISTINCT user_id AS val FROM curated_end_users
        WHERE project_id = {project} AND is_deleted = 0 AND user_id != ''{found}
        ORDER BY val LIMIT {bound.value(int(limit))} OFFSET {bound.value(int(offset))}
    """  # noqa: S608
    return Statement(sql, bound.params)


def traces_of_user_names(
    project_ids: Sequence[str], names: Sequence[str], *, per_name: int
) -> Statement:
    """``val``, ``project_id`` and ``trace_id``: the newest traces of the users
    with exactly these names, at most ``per_name`` for each name."""
    bound = _Bound()
    projects = bound.texts(project_ids)
    sql = f"""
        SELECT val, project_id, trace_id FROM (
            SELECT named.name AS val, ran.pid AS project_id, ran.tid AS trace_id,
                row_number() OVER (PARTITION BY named.name
                    ORDER BY ran.st DESC, ran.tid) AS place
            FROM (
                SELECT end_user_id AS uid, user_id AS name FROM curated_end_users
                WHERE project_id IN {projects} AND is_deleted = 0
                  AND user_id IN {bound.texts(names)}
            ) AS named
            INNER JOIN (
                SELECT user_id AS uid, project_id AS pid, trace_id AS tid,
                    min(start_ns) AS st
                FROM spans WHERE project_id IN {projects} AND is_deleted = 0
                  AND user_id != '' GROUP BY uid, pid, tid
            ) AS ran ON ran.uid = named.uid
        ) AS placed
        WHERE place <= {bound.value(int(per_name))}
    """  # noqa: S608
    return Statement(sql, bound.params)


def traces_with_attribute(
    project_id: str, trace_ids: Sequence[str], key: str
) -> Statement:
    """Those of the traces that have a live span with this attribute: a text, a
    number or a boolean."""
    bound = _Bound()
    return Statement(
        "SELECT trace_id, count() AS n FROM spans "  # noqa: S608
        f"WHERE project_id = {bound.value(str(project_id))} AND is_deleted = 0 "
        f"AND trace_id IN {bound.texts(trace_ids)} "
        f"AND attributes[{bound.value(key, 'String')}] IS NOT NULL GROUP BY trace_id",
        bound.params,
    )


def traces_of_sessions(
    project_ids: Sequence[str], raw_ids: Sequence[str], *, per_session: int
) -> Statement:
    """``raw``, ``project_id`` and ``trace_id`` of the sessions' newest traces."""
    bound = _Bound()
    sql = f"""
        SELECT raw, project_id, trace_id FROM (
            SELECT ran.raw AS raw, ran.pid AS project_id, ran.tid AS trace_id,
                row_number() OVER (PARTITION BY ran.raw ORDER BY ran.st DESC, ran.tid)
                    AS place
            FROM (
                SELECT session_id AS raw, project_id AS pid, trace_id AS tid,
                    min(start_ns) AS st
                FROM spans WHERE project_id IN {bound.texts(project_ids)}
                  AND is_deleted = 0 AND session_id IN {bound.texts(raw_ids)}
                GROUP BY raw, pid, tid
            ) AS ran
        ) AS placed
        WHERE place <= {bound.value(int(per_session))}
    """  # noqa: S608
    return Statement(sql, bound.params)


# -- users --------------------------------------------------------------------------------------------


# A filter or sort column -> the row's own column.
USER_COLUMNS: dict[str, str] = {
    "user_id": "user_id",
    "user_id_type": "user_id_type",
    "user_id_hash": "user_id_hash",
    "activated_at": "activated_at",
    "created_at": "activated_at",
    "last_active": "last_active",
    "num_active_days": "num_active_days",
    "active_days": "num_active_days",
    "total_cost": "total_cost",
    "cost": "total_cost",
    "avg_cost": "total_cost",
    "total_tokens": "total_tokens",
    "tokens": "total_tokens",
    "input_tokens": "input_tokens",
    "prompt_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "completion_tokens": "output_tokens",
    "num_traces": "num_traces",
    "traffic": "num_traces",
    "num_sessions": "num_sessions",
    "avg_session_duration": "avg_session_duration",
    "avg_trace_latency": "avg_trace_latency",
    "avg_latency": "avg_trace_latency",
    "latency": "avg_trace_latency",
    "latency_ms": "avg_trace_latency",
    "num_llm_calls": "num_llm_calls",
    "num_guardrails_triggered": "num_guardrails_triggered",
    "num_traces_with_errors": "num_traces_with_errors",
    "bool_eval_pass_rate": "bool_eval_pass_rate",
    "eval_score": "bool_eval_pass_rate",
    "avg_output_float": "avg_output_float",
    "project_id": "project_id",
    "end_user_id": "end_user_id",
}
_USER_TEXTS = frozenset({"user_id", "user_id_type", "user_id_hash"})
_USER_TIMES = frozenset({"activated_at", "last_active"})
USER_SESSION_METRICS = ("num_sessions", "avg_session_duration")
USER_LATENCY_METRICS = ("avg_trace_latency",)
USER_DAY_METRICS = ("num_active_days",)
USER_EVAL_METRICS = ("bool_eval_pass_rate", "avg_output_float")
# Metrics with a read of their own, in the order they are joined.
_METRIC_GROUPS = {
    "by_session": USER_SESSION_METRICS,
    "by_latency": USER_LATENCY_METRICS,
    "by_day": USER_DAY_METRICS,
    "by_eval": USER_EVAL_METRICS,
}


def is_user_output_filter(item: Mapping[str, Any]) -> bool:
    """A filter on a column of the user's row. A custom attribute may have the
    same name; what it says it is wins."""
    if filter_col_type(item) in _NON_NATIVE_TYPES or is_time_filter(item):
        return False
    property_id = str(item.get("property_id") or item.get("propertyId") or "")
    if property_id.startswith("custom_attribute:"):
        return False
    return filter_column(item) in USER_COLUMNS


def is_user_date_filter(item: Mapping[str, Any]) -> bool:
    """The request window. A user's own ``created_at`` has no date type."""
    return is_time_filter(item) and _filter_type(filter_config(item)) in {
        "datetime",
        "date",
    }


class UserPage(_Page):
    """The users of the projects with a span in the window. A user is one row
    of ``curated_end_users``, so one name in two projects is two users."""

    RAW = "user_id"
    REMAP = USER_REMAP
    NEGATION_IS_ABSENCE = True

    def __init__(
        self,
        *,
        organization_id: str,
        search: str | None = None,
        sort_params: Sequence[Mapping[str, Any]] | None = None,
        eval_config_ids: Sequence[str] | None = None,
        end_user_id: str | None = None,
        **scope: Any,
    ) -> None:
        """``end_user_id`` keeps the page to one user, by any of the user's ids.
        ``eval_config_ids`` are the evals of the metric columns."""
        super().__init__(**scope)
        self.end_user_id = str(end_user_id) if end_user_id is not None else None
        self.organization_id = str(organization_id)
        self.search = search.strip() if search else ""
        self.sort_params = [dict(item) for item in sort_params or ()]
        self.eval_config_ids = eval_config_ids or []
        self.order_clause()

    def _is_custom_attribute(self, item: Mapping[str, Any]) -> bool:
        # A Users filter on a name that is no column of the row and no span
        # dimension has always been one on a custom attribute.
        return filter_column(item) not in SPAN_DIMENSIONS or super()._is_custom_attribute(item)

    @staticmethod
    def _source(column: str) -> str:
        for alias, names in _METRIC_GROUPS.items():
            if column in names:
                return f"{alias}.{column}"
        if column in _USER_TIMES:
            return f"base.{column}_us" if column == "last_active" else f"who.{column}_us"
        if column == "end_user_id":
            return "base.k"
        if column in {"user_id", "user_id_type", "user_id_hash", "project_id"}:
            return f"who.{column}"
        return f"base.{column}"

    def order_clause(self) -> str:
        parts: list[str] = []
        for item in self.sort_params:
            column = USER_COLUMNS.get(filter_column(item))
            if column is None:
                raise UnsupportedBoundedUserListQuery("unsupported user sort column")
            direction = str(item.get("direction") or "desc").upper()
            direction = direction if direction in {"ASC", "DESC"} else "DESC"
            parts.append(f"{self._source(column)} {direction} NULLS LAST")
        if not parts:
            parts.append("base.last_active_us DESC")
        if not any(part.startswith("base.k ") for part in parts):
            parts.append("base.k DESC")
        return ", ".join(parts)

    def _only(self, bound: _Bound, raw_ids: Sequence[str] | None) -> str:
        return f" AND user_id IN {bound.texts(raw_ids)}" if raw_ids is not None else ""

    def _base(self, bound: _Bound) -> str:
        """One row per user: last active time, traces, usage, and errors.

        Core totals aggregate directly by ``user_id`` on TrajectDB's single-key
        Path 4.0 without reading shredded attributes; usage marks and repeating
        summary wrappers are adjusted in sparse delta CTEs, and merged users
        (``end_user_id_remap``) run on a guarded path.
        """
        scope = self._scope(bound)
        deltas = _usage_delta_ctes(
            "user_id",
            scope,
            per_project=False,
            include_priced=True,
            include_session_extras=False,
        )
        return f"""
            WITH rmap AS (
                SELECT any_id, survivor FROM ({self._map(USER_REMAP)}) AS rm
            ), base_raw AS (
                SELECT user_id AS k,
                    max(start_ns) AS last_start, max(end_ns) AS last_end,
                    uniqExact(trace_id) AS num_traces,
                    sum(cost_usd) AS raw_cost, sum(total_tokens) AS raw_tokens,
                    sum(input_tokens) AS raw_input, sum(output_tokens) AS raw_output,
                    countIf({_CORE_PRICED}) AS raw_priced,
                    countIf(kind = 'LLM') AS num_llm_calls,
                    uniqExactIf(trace_id, kind = 'GUARDRAIL') AS num_guardrails_triggered,
                    uniqExactIf(trace_id, status = 'ERROR') AS num_traces_with_errors
                FROM spans WHERE {scope} GROUP BY k
            ), active_rmap AS (
                SELECT any_id, survivor FROM rmap
                WHERE any_id IN (SELECT k FROM base_raw)
            ), merged_core AS (
                SELECT k,
                    max(last_start) AS last_start, max(last_end) AS last_end,
                    count() AS num_traces, sum(raw_cost) AS raw_cost,
                    sum(raw_tokens) AS raw_tokens, sum(raw_input) AS raw_input,
                    sum(raw_output) AS raw_output, sum(raw_priced) AS raw_priced,
                    sum(num_llm_calls) AS num_llm_calls,
                    countIf(trace_guards > 0) AS num_guardrails_triggered,
                    countIf(trace_errors > 0) AS num_traces_with_errors
                FROM (
                    SELECT active_rmap.survivor AS k, m.tid AS tid,
                        max(m.last_start) AS last_start, max(m.last_end) AS last_end,
                        sum(m.raw_cost) AS raw_cost, sum(m.raw_tokens) AS raw_tokens,
                        sum(m.raw_input) AS raw_input, sum(m.raw_output) AS raw_output,
                        sum(m.raw_priced) AS raw_priced, sum(m.num_llm_calls) AS num_llm_calls,
                        sum(m.guards) AS trace_guards, sum(m.errors) AS trace_errors
                    FROM (
                        SELECT user_id AS raw, trace_id AS tid,
                            max(start_ns) AS last_start, max(end_ns) AS last_end,
                            sum(cost_usd) AS raw_cost, sum(total_tokens) AS raw_tokens,
                            sum(input_tokens) AS raw_input, sum(output_tokens) AS raw_output,
                            countIf({_CORE_PRICED}) AS raw_priced,
                            countIf(kind = 'LLM') AS num_llm_calls,
                            countIf(kind = 'GUARDRAIL') AS guards,
                            countIf(status = 'ERROR') AS errors
                        FROM spans
                        WHERE (SELECT count() FROM active_rmap) > 0 AND {scope}
                          AND user_id IN (SELECT any_id FROM active_rmap)
                        GROUP BY raw, tid
                    ) AS m INNER JOIN active_rmap ON active_rmap.any_id = m.raw
                    GROUP BY k, tid
                ) AS mbt GROUP BY k
            ), core AS (
                SELECT * FROM base_raw
                WHERE (SELECT count() FROM active_rmap) = 0 OR k NOT IN (SELECT any_id FROM active_rmap)
                UNION ALL
                SELECT * FROM merged_core
            ), {deltas}
            SELECT core.k AS k,
                {_ns_to_us("greatest(ifNull(core.last_end, core.last_start), core.last_start)")}
                    AS last_active_us,
                core.num_traces AS num_traces,
                round(core.raw_cost + ifNull(d.d_cost, 0), 12) AS known_cost,
                core.raw_priced + ifNull(d.d_priced, 0) AS priced,
                ifNull(d.d_unpriced, 0) AS unpriced,
                if(ifNull(d.d_unpriced, 0) > 0, NULL,
                    round(core.raw_cost + ifNull(d.d_cost, 0), 12)) AS total_cost,
                core.raw_tokens + ifNull(d.d_tokens, 0) AS total_tokens,
                core.raw_input + ifNull(d.d_input, 0) AS input_tokens,
                core.raw_output + ifNull(d.d_output, 0) AS output_tokens,
                core.num_llm_calls AS num_llm_calls,
                core.num_guardrails_triggered AS num_guardrails_triggered,
                core.num_traces_with_errors AS num_traces_with_errors
            FROM core
            LEFT JOIN usage_delta AS d ON d.k = core.k
        """  # noqa: S608

    def _who(self, bound: _Bound) -> str:
        """The stored name of every user, by surviving id. Of a merged user it is
        the name of the id seen first most recently; each id has one live row."""
        return f"""
            SELECT ifNull(ids.survivor, named.uid) AS k,
                min(named.pid) AS project_id,
                argMax(named.name, (named.seen, named.uid)) AS user_id,
                argMax(named.name_type, (named.seen, named.uid)) AS user_id_type,
                argMax(named.name_hash, (named.seen, named.uid)) AS user_id_hash,
                min(named.seen) AS activated_at_us
            FROM (
                SELECT end_user_id AS uid, project_id AS pid, user_id AS name,
                    user_id_type AS name_type, user_id_hash AS name_hash,
                    toUnixTimestamp64Micro(first_seen) AS seen
                FROM curated_end_users
                WHERE project_id IN {{projects:Array(String)}} AND is_deleted = 0
                  AND org_id IN ({bound.value(self.organization_id)}, '')
            ) AS named
            LEFT JOIN ({self._map(USER_REMAP)}) AS ids ON ids.any_id = named.uid
            GROUP BY k
        """  # noqa: S608

    def _metric(
        self,
        bound: _Bound,
        group: str,
        raw_ids: Sequence[str] | None = None,
        *,
        only_sql: str = "",
    ) -> str:
        """A relation of ``k`` and the metrics of one of ``_METRIC_GROUPS``."""
        only = only_sql or self._only(bound, raw_ids)
        scope = self._scope(bound) + only
        if group == "by_session":
            return f"""
                WITH umap AS (
                    SELECT any_id, survivor FROM ({self._map(USER_REMAP)}) AS u
                ), smap AS (
                    SELECT any_id, survivor FROM ({self._map(SESSION_REMAP)}) AS s
                ), pairs AS (
                    SELECT user_id AS uid, session_id AS sid, min(start_ns) AS st,
                        max(end_ns) AS en
                    FROM spans WHERE {scope} AND session_id != ''
                      AND session_id != '{NIL_UUID}' GROUP BY uid, sid
                ), active_umap AS (
                    SELECT any_id, survivor FROM umap WHERE any_id IN (SELECT uid FROM pairs)
                ), active_smap AS (
                    SELECT any_id, survivor FROM smap WHERE any_id IN (SELECT sid FROM pairs)
                )
                SELECT k, count() AS num_sessions,
                    avg((en - st) / 1000000000) AS avg_session_duration
                FROM (
                    SELECT uid AS k, sid, st, ifNull(en, st) AS en FROM pairs
                    WHERE (SELECT count() FROM active_umap) = 0
                      AND (SELECT count() FROM active_smap) = 0
                    UNION ALL
                    SELECT ifNull(active_umap.survivor, p.uid) AS k,
                        ifNull(active_smap.survivor, p.sid) AS sid,
                        min(p.st) AS st, max(ifNull(p.en, p.st)) AS en
                    FROM pairs AS p
                    LEFT JOIN active_umap ON active_umap.any_id = p.uid
                    LEFT JOIN active_smap ON active_smap.any_id = p.sid
                    WHERE (SELECT count() FROM active_umap) > 0
                       OR (SELECT count() FROM active_smap) > 0
                    GROUP BY k, sid
                ) AS sessions GROUP BY k
            """  # noqa: S608
        if group == "by_latency":
            return self._latency_by_owner(bound, only)
        if group == "by_day":
            return f"""
                WITH umap AS (
                    SELECT any_id, survivor FROM ({self._map(USER_REMAP)}) AS u
                ), days AS (
                    SELECT user_id AS raw, toStartOfDay(start_ns) AS day FROM spans
                    WHERE {scope} GROUP BY raw, day
                ), active_umap AS (
                    SELECT any_id, survivor FROM umap WHERE any_id IN (SELECT raw FROM days)
                )
                SELECT k, num_active_days FROM (
                    SELECT raw AS k, count() AS num_active_days FROM days
                    WHERE (SELECT count() FROM active_umap) = 0 GROUP BY k
                    UNION ALL
                    SELECT ifNull(active_umap.survivor, d.raw) AS k,
                        uniqExact(d.day) AS num_active_days
                    FROM days AS d LEFT JOIN active_umap ON active_umap.any_id = d.raw
                    WHERE (SELECT count() FROM active_umap) > 0 GROUP BY k
                ) AS d_all
            """  # noqa: S608
        configs, home = self._home_of_eval(bound, self.eval_config_ids)
        inner = f"""
            SELECT owned.raw AS raw, evals.passed AS passed, evals.judged AS judged,
                evals.score AS score, evals.scored AS scored
            FROM (
                SELECT user_id AS raw, project_id AS pid, trace_id AS tid
                FROM spans WHERE {scope} GROUP BY raw, pid, tid
            ) AS owned
            INNER JOIN (
                SELECT trace_id AS tid, {home} AS pid,
                    countIf(output_bool = true) AS passed,
                    countIf(output_bool IS NOT NULL) AS judged,
                    sum(ifNull(output_float, 0)) AS score,
                    countIf(output_float IS NOT NULL) AS scored
                FROM {EVAL_TABLE}
                WHERE {EVAL_LIVE_PREDICATE} AND {EVAL_COMPLETED_PREDICATE}
                  AND ifNull(trace_id, '') != ''
                  AND custom_eval_config_id IN {configs}
                GROUP BY tid, pid
            ) AS evals ON evals.tid = owned.tid
            WHERE evals.pid = owned.pid
        """  # noqa: S608
        return self._merged(
            inner,
            "100 * sum(x.passed) / nullIf(sum(x.judged), 0) AS bool_eval_pass_rate, "
            "sum(x.score) / nullIf(sum(x.scored), 0) AS avg_output_float",
        )

    def _is_one_of(self, bound: _Bound, ids: Sequence[Any]) -> str:
        """Whether the row is one of these users, each named by any of its ids."""
        return f"""base.k IN (
            SELECT ifNull(ids.survivor, asked.id)
            FROM (SELECT arrayJoin({bound.texts(ids)}) AS id) AS asked
            LEFT JOIN ({self._map(USER_REMAP)}) AS ids ON ids.any_id = asked.id
        )"""  # noqa: S608

    def _matching(self, bound: _Bound, metrics: Iterable[str] = ()) -> str:
        """``FROM ... WHERE ...`` of the users that meet every filter. A group
        of ``metrics`` that no filter or sort needs is joined for its values."""
        conditions: list[str] = []
        if self.end_user_id is not None:
            conditions.append(self._is_one_of(bound, [self.end_user_id]))
        needed = {
            col
            for item in self.sort_params
            if (col := USER_COLUMNS.get(filter_column(item))) is not None
        }
        needed |= set(metrics)
        leaves: list[tuple[int, Mapping[str, Any]]] = []
        for index, item in enumerate(self.filters):
            if is_user_date_filter(item) or is_time_filter(item):
                continue
            if not is_user_output_filter(item):
                leaves.append((index, item))
                continue
            column = USER_COLUMNS[filter_column(item)]
            needed.add(column)
            op = _filter_op(filter_config(item))
            if column == "end_user_id" and op in {"equals", "in", "not_equals", "not_in"}:
                same = self._is_one_of(bound, _as_list(_filter_value(filter_config(item))))
                conditions.append(f"NOT ({same})" if op in _NEGATED else same)
                continue
            kind = (
                "id"
                if column in {"project_id", "end_user_id"}
                else "text"
                if column in _USER_TEXTS
                else "time"
                if column in _USER_TIMES
                else "number"
            )
            conditions.append(
                computed_condition(
                    bound, self._source(column), filter_config(item), kind=kind
                )
            )
        if self.search:
            conditions.append(_text_match(bound, "who.user_id", "contains", self.search))
        joins, leaf_conditions = self._leaf_joins(bound, leaves)
        for group, names in _METRIC_GROUPS.items():
            if needed & set(names):
                relation = self._metric(bound, group)
                joins.append(f"LEFT JOIN ({relation}) AS {group} ON {group}.k = base.k")
        where = " AND ".join([*conditions, *leaf_conditions]) or "1 = 1"
        return (
            f"FROM ({self._base(bound)}) AS base "  # noqa: S608
            f"INNER JOIN ({self._who(bound)}) AS who ON who.k = base.k "
            f"{' '.join(joins)} WHERE {where}"
        )

    # -- statements -------------------------------------------------------------------

    def activity_leaves(self) -> list[int]:
        """The numbers of the filters whose newest matching span can order a
        cursor page: the positive ones on a custom attribute, then those on a
        span dimension."""
        if self.sort_params:
            return []
        attributes: list[int] = []
        dimensions: list[int] = []
        for index, item in enumerate(self.filters):
            op = _filter_op(filter_config(item))
            if (
                is_time_filter(item)
                or is_user_output_filter(item)
                or filter_col_type(item) in _RELATION_TYPES | {"SKILL"}
                or filter_column(item) in _ANNOTATION_COLUMNS | {"has_eval"}
                or op in _NEGATED
                or op == "is_null"
            ):
                continue
            if filter_col_type(item) == "SPAN_ATTRIBUTE" or self._is_custom_attribute(item):
                attributes.append(index)
            else:
                dimensions.append(index)
        return attributes + dimensions

    def _early_metric_groups(self) -> set[str]:
        """Metric groups referenced by filters or sorts (required before paging)."""
        needed = {
            col
            for item in self.sort_params
            if (col := USER_COLUMNS.get(filter_column(item))) is not None
        }
        for item in self.filters:
            if (
                not is_user_date_filter(item)
                and not is_time_filter(item)
                and is_user_output_filter(item)
                and (col := USER_COLUMNS.get(filter_column(item))) is not None
            ):
                needed.add(col)
        return {group for group, names in _METRIC_GROUPS.items() if needed & set(names)}

    def page(
        self,
        *,
        limit: int,
        offset: int = 0,
        before: tuple[datetime, str] | None = None,
        activity_leaf: int | None = None,
        metrics: Sequence[str] = (),
    ) -> Statement:
        """A page of users, newest activity first unless sorted. With
        ``activity_leaf`` that is the newest activity that matches the filter of
        that number. ``ordered_at`` is the time a cursor goes on from, and
        ``total_count`` counts the users that match (below ``before``).

        ``metrics`` adds columns of ``_METRIC_GROUPS`` to the row. Groups not
        referenced by a filter or sort are deferred to the paginated rows."""
        bound = self._start()
        known = {name for names in _METRIC_GROUPS.values() for name in names}
        if unknown := set(metrics) - known:
            raise ValueError(f"unknown user metric: {', '.join(sorted(unknown))}")
        order = self.order_clause()
        early_groups = self._early_metric_groups()
        requested_groups = [
            group for group, names in _METRIC_GROUPS.items() if set(metrics) & set(names)
        ]
        deferred_groups = [group for group in requested_groups if group not in early_groups]
        early_metrics = [
            name
            for name in metrics
            if any(name in _METRIC_GROUPS[g] for g in early_groups)
        ]
        matching = self._matching(bound, early_metrics)
        moment_sql = "base.last_active_us"
        if activity_leaf is not None:
            moment_sql = _ns_to_us(f"leaf{int(activity_leaf)}.newest")
            order = f"{moment_sql} DESC, base.k DESC"
        if before is not None:
            if self.sort_params:
                raise ValueError("a cursor page has the default order")
            moment = bound.value(to_ns(before[0]) // 1000)
            matching += (
                f" AND ({moment_sql} < {moment} OR ({moment_sql} = {moment} "
                f"AND base.k < {bound.value(before[1], 'String')}))"
            )
        early_extra = "".join(f"{self._source(name)} AS {name}, " for name in early_metrics)
        core_select = f"""
            SELECT base.k AS end_user_id, who.project_id AS project_id,
                who.user_id AS user_id, who.user_id_type AS user_id_type,
                who.user_id_hash AS user_id_hash, who.activated_at_us AS activated_at_us,
                base.last_active_us AS last_active_us, base.num_traces AS num_traces,
                base.known_cost AS total_cost, base.priced AS known_cost_fact_count,
                base.unpriced AS unknown_cost_fact_count,
                base.total_tokens AS total_tokens, base.input_tokens AS input_tokens,
                base.output_tokens AS output_tokens, base.num_llm_calls AS num_llm_calls,
                base.num_guardrails_triggered AS num_guardrails_triggered,
                base.num_traces_with_errors AS num_traces_with_errors,
                {early_extra}{moment_sql} AS ordered_at_us, count() OVER () AS total_count"""
        limit_sql = f"LIMIT {bound.value(int(limit))} OFFSET {bound.value(int(offset))}"
        if not deferred_groups:
            sql = f"""
                {core_select}
                {matching}
                ORDER BY {order}
                {limit_sql}
            """  # noqa: S608
            return Statement(sql, bound.params)

        only_paged = (
            " AND (SELECT count() FROM paged) > 0 "
            "AND user_id IN (SELECT raw_id FROM page_raw_ids)"
        )
        deferred_joins = []
        for group in deferred_groups:
            relation = self._metric(bound, group, only_sql=only_paged)
            deferred_joins.append(
                f"LEFT JOIN ({relation}) AS {group} ON {group}.k = p.end_user_id"
            )
        out_metrics = "".join(
            f"p.{name} AS {name}, "
            if name in early_metrics
            else f"{self._source(name)} AS {name}, "
            for name in metrics
        )
        sql = f"""
            WITH page_umap AS (
                SELECT any_id, survivor FROM ({self._map(USER_REMAP)}) AS u
            ), paged AS (
                {core_select},
                    row_number() OVER (ORDER BY {order}) AS __ord
                {matching}
                ORDER BY {order}
                {limit_sql}
            ), page_raw_ids AS (
                SELECT end_user_id AS raw_id FROM paged
                UNION ALL
                SELECT any_id AS raw_id FROM page_umap
                WHERE survivor IN (SELECT end_user_id FROM paged)
            )
            SELECT p.end_user_id AS end_user_id, p.project_id AS project_id,
                p.user_id AS user_id, p.user_id_type AS user_id_type,
                p.user_id_hash AS user_id_hash, p.activated_at_us AS activated_at_us,
                p.last_active_us AS last_active_us, p.num_traces AS num_traces,
                p.total_cost AS total_cost,
                p.known_cost_fact_count AS known_cost_fact_count,
                p.unknown_cost_fact_count AS unknown_cost_fact_count,
                p.total_tokens AS total_tokens, p.input_tokens AS input_tokens,
                p.output_tokens AS output_tokens, p.num_llm_calls AS num_llm_calls,
                p.num_guardrails_triggered AS num_guardrails_triggered,
                p.num_traces_with_errors AS num_traces_with_errors,
                {out_metrics}p.ordered_at_us AS ordered_at_us, p.total_count AS total_count
            FROM paged AS p
            {" ".join(deferred_joins)}
            ORDER BY p.__ord
        """  # noqa: S608
        return Statement(sql, bound.params)

    def ids(self, *, limit: int, after: str | None = None) -> Statement:
        """Every matching user's id, in id order, a batch at a time."""
        bound = self._start()
        matching = self._matching(bound)
        if after is not None:
            matching += f" AND base.k > {bound.value(after, 'String')}"
        sql = (
            f"SELECT base.k AS end_user_id {matching} "
            f"ORDER BY base.k LIMIT {bound.value(int(limit))}"
        )
        return Statement(sql, bound.params)

    def page_metrics(self, group: str, raw_ids: Sequence[str]) -> Statement:
        """One group of metrics for the users of a page."""
        if group not in _METRIC_GROUPS:
            raise ValueError("unknown metric group")
        bound = self._start()
        columns = ", ".join(_METRIC_GROUPS[group])
        relation = self._metric(bound, group, raw_ids)
        return Statement(
            f"SELECT k AS end_user_id, {columns} FROM ({relation}) AS m",  # noqa: S608
            bound.params,
        )

    def page_attributes(self, raw_ids: Sequence[str], keys: Sequence[str]) -> Statement:
        """``end_user_id``, ``key`` and ``value_json``: every distinct value the
        users' spans have for these attributes."""
        bound = self._start()
        name = f"arrayJoin({bound.texts(keys)})"
        sql = f"""
            SELECT DISTINCT ifNull(ids.survivor, x.raw) AS end_user_id, x.key AS key,
                x.value_json AS value_json
            FROM (
                SELECT raw, key, if(own IS NOT NULL, toJSONString(own),
                    JSONExtractRaw(ifNull(extra, ''), key)) AS value_json
                FROM (
                    SELECT user_id AS raw, {name} AS key, attributes[key] AS own,
                        attributes_extra AS extra
                    FROM spans WHERE {self._scope(bound)}{self._only(bound, raw_ids)}
                ) AS expanded
            ) AS x
            LEFT JOIN ({self._map(USER_REMAP)}) AS ids ON ids.any_id = x.raw
            WHERE ifNull(x.value_json, '') NOT IN ('', 'null')
            ORDER BY end_user_id, key, value_json
        """  # noqa: S608
        return Statement(sql, bound.params)


def metric_groups(fields: Iterable[str]) -> list[str]:
    """The groups of ``UserPage.page_metrics`` that hold these fields."""
    wanted = set(fields)
    return [group for group, names in _METRIC_GROUPS.items() if wanted & set(names)]


# -- what a filter needs from PostgreSQL ----------------------------------------------------------------


def eval_config_lookup(
    project_ids: Sequence[str],
) -> Callable[[str], tuple[EvalConfigs, str]]:
    """``eval_configs`` of a page: the live eval configs of these projects that
    an id names (a config's own id, or a template's), each with its project, and
    the output type. An empty id asks for all of them. The eval table knows no
    project, so this is what keeps another customer's evals out."""
    projects = [str(value) for value in project_ids]
    known: dict[str, tuple[EvalConfigs, str]] = {}

    def look_up(eval_id: str) -> tuple[EvalConfigs, str]:
        from django.core.exceptions import ValidationError

        from model_hub.models.evals_metric import EvalTemplate
        from tracer.models.custom_eval_config import CustomEvalConfig

        configs = CustomEvalConfig.no_workspace_objects.filter(
            project_id__in=projects, deleted=False
        )
        if not eval_id:
            every = configs.values_list("id", "project_id")
            return EvalConfigs({str(one): str(project) for one, project in every}), ""
        try:
            named = configs.filter(id=eval_id)
            if not named.exists():
                named = configs.filter(eval_template_id=eval_id)
            found = list(named.values_list("id", "project_id", "eval_template_id"))
        except (TypeError, ValueError, ValidationError):
            return EvalConfigs({}), "SCORE"
        output = "SCORE"
        if found:
            stored = (
                EvalTemplate.no_workspace_objects.filter(id=found[0][2], deleted=False)
                .values_list("config", flat=True)
                .first()
            )
            if isinstance(stored, dict):
                named_output = str(stored.get("output") or "").upper()
                named_output = named_output.replace("/", "_").replace(" ", "_")
                if named_output in {"PASS_FAIL", "CHOICE", "CHOICES", "SCORE"}:
                    output = named_output
        return EvalConfigs({str(one): str(project) for one, project, _ in found}), output

    def cached(eval_id: str) -> tuple[EvalConfigs, str]:
        if eval_id not in known:
            known[eval_id] = look_up(eval_id)
        return known[eval_id]

    return cached


def skill_trace_lookup(
    project_ids: Sequence[str],
    window: RequestWindow,
    filters: Sequence[Mapping[str, Any]],
    verified_identities: Callable[[], Iterable[Sequence[Any]]],
) -> Callable[[list[Mapping[str, Any]]], Statement]:
    """``skill_traces`` of a page: the traces of each project that all of its
    skill filters select together."""

    def traces(items: list[Mapping[str, Any]]) -> Statement:
        from tracer.services.trajectdb.query_builders.trace_skills import (
            SkillTraceFilter,
        )
        from tracer.services.trajectdb.skill_bounds import SkillEvidenceWindow

        identities = [tuple(one) for one in verified_identities()]
        branches: list[str] = []
        params: dict[str, Any] = {}
        for number, project_id in enumerate(project_ids):
            selected = SkillTraceFilter(
                project_id,
                items,
                SkillEvidenceWindow.from_bounds(window.start, window.end, filters),
                identities,
            )
            if selected.root_statuses:
                raise UnsupportedFilterShapeError("a skill root status needs a trace")
            ctes = f"WITH {', '.join(selected.ctes)} " if selected.ctes else ""
            branch = f"{ctes}{selected.traces_sql()}"
            own = {**selected.window.params, **selected.params}
            for name in sorted(own, key=len, reverse=True):
                branch = branch.replace(f"{{{name}:", f"{{skills{number}_{name}:")
            params.update({f"skills{number}_{name}": v for name, v in own.items()})
            params[f"skills{number}_home"] = str(project_id)
            branches.append(
                f"SELECT {{skills{number}_home:String}} AS project_id, trace_id "  # noqa: S608
                f"FROM ({branch}) AS skilled{number}"
            )
        return Statement(" UNION ALL ".join(branches), params)

    return traces


# -- the lists of one project, for what stands beside them ------------------------------------------------


def _project_lookups(
    project_id: str, filters: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """What an eval or a skill filter needs from PostgreSQL, asked only when
    there is such a filter."""

    def identities() -> Iterable[Sequence[Any]]:
        from tracer.services.trajectdb.skill_graph import published_versions

        return published_versions(project_id)[0]

    window = RequestWindow.of(filters)
    return {
        "project_ids": [project_id],
        "filters": filters,
        "window": window,
        "eval_configs": eval_config_lookup([project_id]),
        "skill_traces": skill_trace_lookup([project_id], window, filters, identities),
    }


def session_page(project_id: str, filters: Sequence[Mapping[str, Any]]) -> SessionPage:
    """The Sessions list of a project with these filters, as its page shows it."""
    labels = None
    if any(filter_column(item) == "has_annotation" for item in filters):
        from tracer.utils.helper import get_annotation_labels_for_project

        found = get_annotation_labels_for_project(project_id)
        labels = [str(label) for label in found.values_list("id", flat=True)]
    return SessionPage(
        annotation_labels=labels, **_project_lookups(project_id, filters)
    )


def user_page(
    project_id: str,
    filters: Sequence[Mapping[str, Any]],
    organization_id: str,
    *,
    end_user_id: str | None = None,
) -> UserPage:
    """The Users list of a project with these filters, as its page shows it."""
    lookups = _project_lookups(project_id, filters)
    of_evals = any(
        is_user_output_filter(item)
        and USER_COLUMNS[filter_column(item)] in USER_EVAL_METRICS
        for item in filters
    )
    return UserPage(
        organization_id=organization_id,
        end_user_id=end_user_id,
        eval_config_ids=lookups["eval_configs"]("")[0] if of_evals else None,
        **lookups,
    )


__all__ = [
    "END_USER_COLUMNS",
    "SESSION_ID_COLUMNS",
    "SESSION_SORTS",
    "SESSION_SYSTEM_METRICS",
    "SPAN_DIMENSIONS",
    "USER_COLUMNS",
    "USER_EVAL_METRICS",
    "EvalConfigs",
    "RequestWindow",
    "SessionPage",
    "Statement",
    "UnsupportedFilterShapeError",
    "UnsupportedBoundedUserListQuery",
    "UserPage",
    "canonical_session_id",
    "eval_config_lookup",
    "filter_col_type",
    "filter_column",
    "filter_config",
    "from_us",
    "is_time_filter",
    "is_user_date_filter",
    "is_user_output_filter",
    "like_pattern",
    "metric_groups",
    "parse_time",
    "read_rows",
    "root_attribute_rows",
    "session_eval_count",
    "session_eval_rows",
    "session_name_values",
    "session_newest_user",
    "session_page",
    "session_series_points",
    "session_totals",
    "session_trace_words",
    "session_traces",
    "skill_trace_lookup",
    "survivor_map_sql",
    "trace_eval_scores",
    "traces_of_sessions",
    "traces_of_user_names",
    "traces_with_attribute",
    "user_name_values",
    "user_page",
]
