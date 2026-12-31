"""TrajectDB statements behind the public runs, traces and threads reads.

``PublicObserveQueryBuilder`` compiles the validated filter items of one request
(``translator``) and the request's window into statements. Every value a caller
sent is a bound parameter; a column or an expression is a constant chosen here
by an allowlisted name.

A runs or traces page is read in two steps: a statement over narrow columns
picks the page's spans, and ``TrajectDbSpanReader`` loads them. A trace is
listed at its earliest live root in the window, whatever the order or filter, so
that every trace is listed once: see ``service``.

The ClickHouse migration merged sessions, and a span keeps the session id it was
written with. A session is asked for by any of its ids and read under all of
them; a list shows it once, by the smallest old one (``merged_ids``).

How the filters of a trace work: its name, status, latency, tokens and cost are
those of that root. Any other field, and any attribute, is met when some span
of the trace meets it.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from tracer.services.public_query.fields import SPAN_OWN_TAGS_COLUMN, OrderSpec
from tracer.services.trajectdb.query_builders.merged_ids import (
    SESSION_REMAP,
    every_id_sql,
    stored_id,
    survivor_map_sql,
)
from tracer.services.trajectdb.span_reader import (
    LIVE_SQL,
    ROOT_SQL,
    TYPE_SQL,
    from_ns,
    to_ns,
)
from tracer.services.trajectdb.writers.tags import ENTITY_SPAN, ENTITY_TRACE

# A span whose usage repeats that of its children adds nothing. The key is
# missing on nearly every span and reads NULL, and ``NULL != 'none'`` is not
# true: without the first half every ordinary span would drop out. (An
# ``ifNull`` around the key is right too, but makes the server read each span
# whole: 2.4 s instead of 11 ms on 40,000 spans.)
_ADDITIVE_SQL = (
    "(attrs_string['fi.usage.contribution'] IS NULL "
    "OR attrs_string['fi.usage.contribution'] != 'none')"
)

_US = 1_000
_HOUR = 3_600_000_000_000
_DAY = 24 * _HOUR
# Hours read by the first statements of a page ordered by start time; the one
# after them reads the rest of the window.
_SLICE_HOURS = (2, 12, 48)
_DEFAULT_WINDOW = timedelta(days=30)

_TIME_COLUMNS = frozenset({"start_time", "created_at"})
_COMPARATORS = {
    "equals": "=",
    "not_equals": "!=",
    "greater_than": ">",
    "greater_than_or_equal": ">=",
    "less_than": "<",
    "less_than_or_equal": "<=",
}
_NEGATED = frozenset({"not_equals", "not_in", "not_contains"})


def group_text(value: Any) -> str:
    """A group value as text. The server matches a number or a boolean with it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


class TimeSlice(NamedTuple):
    """One part of a request window: ``[start_ns, end_ns)``. ``narrow`` is False
    for the part that is the window's rest."""

    start_ns: int
    end_ns: int
    narrow: bool


@dataclass(frozen=True)
class Window:
    """The half-open request window, in epoch nanoseconds, and the ranges cut out
    of it."""

    start_ns: int
    end_ns: int
    excluded: tuple[tuple[int, int], ...] = ()

    @property
    def start(self) -> datetime:
        return from_ns(self.start_ns) or datetime(1970, 1, 1, tzinfo=UTC)

    @property
    def end(self) -> datetime:
        return from_ns(self.end_ns) or datetime(1970, 1, 1, tzinfo=UTC)


def _instant(value: Any) -> int:
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return to_ns(value)


def _time_range(operator: str, value: Any) -> tuple[int, int]:
    """The half-open range of the instants that satisfy a comparison. A time has
    microseconds, so one instant is a microsecond wide."""
    if operator in {"between", "not_between"}:
        low, high = (_instant(item) for item in value)
        return low, high
    at = _instant(value)
    return {
        "equals": (at, at + _US),
        "not_equals": (at, at + _US),
        "greater_than": (at + _US, 2**63 - 1),
        "greater_than_or_equal": (at, 2**63 - 1),
        "less_than": (0, at),
        "less_than_or_equal": (0, at + _US),
    }[operator]


def _is_window_item(item: dict[str, Any]) -> bool:
    return (
        item["column_id"] in _TIME_COLUMNS
        and str(item["filter_config"].get("col_type") or "").upper() != "SPAN_ATTRIBUTE"
    )


def request_window(
    filters: Iterable[dict[str, Any]], *, now: datetime | None = None
) -> Window:
    """The window all start-time filters leave. Without an upper bound it ends
    now; without a lower one it is thirty days."""
    now = now or datetime.now(UTC)
    lower: int | None = None
    upper: int | None = None
    excluded = []
    for item in filters:
        if not _is_window_item(item):
            continue
        config = item["filter_config"]
        operator = config["filter_op"]
        if operator == "is_not_null":
            continue
        if operator == "is_null":
            return Window(0, 0)
        low, high = _time_range(operator, config.get("filter_value"))
        if operator in _NEGATED or operator == "not_between":
            excluded.append((low, high))
            continue
        if low > 0:
            lower = low if lower is None else max(lower, low)
        if high < 2**63 - 1:
            upper = high if upper is None else min(upper, high)
    if upper is None:
        upper = to_ns(now)
    if lower is None:
        lower = to_ns(now - _DEFAULT_WINDOW)
    return Window(lower, max(lower, upper), tuple(excluded))


# -- order and position ----------------------------------------------------------

_SPAN_SORT_SQL = {
    "start_time": "start_ns",
    "latency_ms": "duration_ms",
    "cost": "cost_usd",
    "total_tokens": "total_tokens",
    "name": "name",
}
_THREAD_SORT_SQL = {
    "session_start": "session_start",
    "session_end": "session_end",
    "latency_ms": "latency_ms",
    "cost": "cost",
    "total_tokens": "total_tokens",
    "trace_count": "trace_count",
}


# -- filters ---------------------------------------------------------------------


@dataclass
class _Compiled:
    """The filters of one request. ``row`` tests the span itself, or a trace's
    root. Each of ``members`` is a query for the ``trace_id``s that qualify."""

    row: list[str] = field(default_factory=list)
    members: list[str] = field(default_factory=list)


def _like(value: Any, *, inside: bool = False) -> str:
    """An ILIKE pattern that finds ``value`` itself, whatever its case."""
    plain = str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{plain}%" if inside else plain


_NUMBER_COLUMNS = {
    "total_tokens": "total_tokens",
    "prompt_tokens": "input_tokens",
    "completion_tokens": "output_tokens",
    "cost": "cost_usd",
}
_TEXT_COLUMNS = {
    "name": "name",
    "status": "status",
    "model": "model",
    "observation_type": TYPE_SQL,
    "provider": "ifNull(provider, '')",
}
# A trace shows these of its root, so they are tested on the root.
_ROOT_COLUMNS = frozenset({*_NUMBER_COLUMNS, "latency_ms", "name", "status"})


class PublicObserveQueryBuilder:
    """Statements for one project. ``end_user_ids`` turns a sender's user id into
    the ids spans carry; only a filter on the user calls it."""

    def __init__(
        self,
        *,
        project_id: str,
        filters: list[dict] | None = None,
        end_user_ids: Callable[[str], Sequence[str]] | None = None,
    ) -> None:
        if not project_id:
            raise ValueError("public Observe reads are always project scoped")
        self.project_id = str(project_id)
        self.filters = list(filters or [])
        self.window = request_window(self.filters)
        self._end_user_ids = end_user_ids
        self._names = 0

    # -- fragments ---------------------------------------------------------------

    def _bind(self, params: dict[str, Any], value: Any, kind: str) -> str:
        self._names += 1
        name = f"value_{self._names}"
        params[name] = value
        return f"{{{name}:{kind}}}"

    def _scope(self, params: dict[str, Any]) -> str:
        params["project_id"] = self.project_id
        return f"project_id = {{project_id:String}} AND {LIVE_SQL}"

    def _in_window(self, params: dict[str, Any]) -> list[str]:
        params["window_start"] = self.window.start_ns
        params["window_end"] = self.window.end_ns
        predicates = [
            "start_ns >= {window_start:Int64}",
            "start_ns < {window_end:Int64}",
        ]
        for low, high in self.window.excluded:
            predicates.append(
                f"(start_ns < {self._bind(params, low, 'Int64')} "
                f"OR start_ns >= {self._bind(params, high, 'Int64')})"
            )
        return predicates

    @staticmethod
    def _in_part(params: dict[str, Any], start_ns: int, end_ns: int) -> list[str]:
        params["part_start"] = start_ns
        params["part_end"] = end_ns
        return ["start_ns >= {part_start:Int64}", "start_ns < {part_end:Int64}"]

    def _member_scope(self, params: dict[str, Any]) -> str:
        """Every span of the days of the window: a trace qualifies by a child
        that ran a little outside it."""
        params["days_start"] = self.window.start_ns // _DAY * _DAY
        params["days_end"] = -(-self.window.end_ns // _DAY) * _DAY
        return (
            f"{self._scope(params)} AND start_ns >= {{days_start:Int64}} "
            "AND start_ns < {days_end:Int64}"
        )

    def _text(
        self, params: dict[str, Any], column: str, operator: str, value: Any
    ) -> str:
        values = value if isinstance(value, list) else [value]
        inside = operator in {"contains", "not_contains"}
        arms = [
            f"{column} ILIKE {self._bind(params, _like(item, inside=inside), 'String')}"
            for item in values
        ]
        found = f"({' OR '.join(arms)})" if arms else "0 = 1"
        return f"(NOT {found})" if operator in _NEGATED else found

    def _identity(
        self, params: dict[str, Any], column: str, operator: str, value: Any
    ) -> str:
        """An id is compared exactly. A span without one has ``''`` and meets no
        filter on it, not a negated one either."""
        values = [str(item) for item in (value if isinstance(value, list) else [value])]
        listed = self._bind(params, values, "Array(String)")
        if operator in _NEGATED:
            return f"({column} != '' AND {column} NOT IN {listed})"
        return f"{column} IN {listed}"

    def _session(self, params: dict[str, Any], operator: str, value: Any) -> str:
        """``_identity`` of a session, under every id it was merged with."""
        asked = value if isinstance(value, list) else [value]
        values = self._bind(params, [stored_id(item) for item in asked], "Array(String)")
        listed = every_id_sql(SESSION_REMAP, values)
        if operator in _NEGATED:
            return f"(trace_session_id != '' AND trace_session_id NOT IN {listed})"
        return f"(trace_session_id != '' AND trace_session_id IN {listed})"

    def _number(
        self, params: dict[str, Any], column: str, operator: str, value: Any
    ) -> str:
        bound = self._bind(params, float(value), "Float64")
        return f"{column} {_COMPARATORS[operator]} {bound}"

    def _whole_number(
        self, params: dict[str, Any], column: str, operator: str, value: Any
    ) -> str:
        """Compare a stored fraction as the whole number the response shows."""
        value = float(value)
        above, below = math.ceil(value), math.floor(value) + 1

        def edge(comparator: str, limit: int) -> str:
            return f"{column} {comparator} {self._bind(params, limit, 'Float64')}"

        if operator in {"equals", "not_equals"}:
            if value != math.floor(value):
                return "0 = 1" if operator == "equals" else "1 = 1"
            same = f"({edge('>=', above)} AND {edge('<', below)})"
            return same if operator == "equals" else f"(NOT {same})"
        return {
            "greater_than": lambda: edge(">=", below),
            "greater_than_or_equal": lambda: edge(">=", above),
            "less_than": lambda: edge("<", above),
            "less_than_or_equal": lambda: edge("<", below),
        }[operator]()

    def _attribute(self, params: dict[str, Any], key: str, config: dict) -> str:
        """A span without the attribute meets no filter on it: the comparison is
        NULL."""
        operator, value = config["filter_op"], config.get("filter_value")
        name = self._bind(params, key, "String")
        kind = config.get("filter_type")
        if kind == "number":
            return self._number(params, f"attrs_number[{name}]", operator, value)
        if kind == "boolean":
            wanted = value if isinstance(value, bool) else str(value).lower() == "true"
            bound = self._bind(params, wanted, "Bool")
            return f"attrs_bool[{name}] {_COMPARATORS[operator]} {bound}"
        return self._text(params, f"attrs_string[{name}]", operator, value)

    def _tagged(self, params: dict[str, Any], column: str, tags: list[str]) -> str:
        """Whether a stored tag list, JSON text, names one of ``tags``. An item is
        a name or a ``{"name", "color"}`` object."""
        wanted = self._bind(params, [str(tag) for tag in tags], "Array(String)")
        return (
            f"arrayExists(item -> arrayExists(tag -> "
            f"tag = ifNull(JSONExtractString(item, 'name'), "
            f"ifNull(JSONExtract(item, 'String'), '')), {wanted}), "
            f"JSONExtractArrayRaw({column}))"
        )

    def _edited(self, params: dict[str, Any], entity_type: str) -> str:
        params["project_id"] = self.project_id
        return (
            "FROM saved_tags WHERE project_id = {project_id:String} "
            f"AND entity_type = '{entity_type}' AND {LIVE_SQL}"
        )

    def _span_tags(self, params: dict[str, Any], tags: list[str]) -> str:
        """A span is matched on its edited tags when it has any edit, an empty
        list included, and else on the ingested ones."""
        edited = self._edited(params, ENTITY_SPAN)
        wanted = self._bind(params, [str(tag) for tag in tags], "Array(String)")
        return (
            f"(span_id IN (SELECT entity_id {edited} "
            f"AND {self._tagged(params, 'tags', tags)}) "
            f"OR (span_id NOT IN (SELECT entity_id {edited}) AND "
            f"arrayExists(item -> arrayExists(tag -> tag = item, {wanted}), tags)))"
        )

    def _trace_tags(self, params: dict[str, Any], tags: list[str]) -> str:
        edited = self._edited(params, ENTITY_TRACE)
        tagged = self._tagged(params, "tags", tags)
        return (
            f"SELECT trace_id FROM (SELECT entity_id AS trace_id {edited} "
            f"AND {tagged} UNION ALL SELECT trace_id FROM curated_traces "
            f"WHERE project_id = {{project_id:String}} AND {LIVE_SQL} AND {tagged} "
            f"AND trace_id NOT IN (SELECT entity_id {edited})) AS tagged_traces"
        )

    def _compile(self, params: dict[str, Any], *, traces: bool) -> _Compiled:
        compiled = _Compiled()
        for item in self.filters:
            if _is_window_item(item):
                continue
            column, config = item["column_id"], item["filter_config"]
            operator, value = config["filter_op"], config.get("filter_value")
            if str(config.get("col_type") or "").upper() == "SPAN_ATTRIBUTE":
                condition = self._attribute(params, column, config)
            elif column == "tags" and traces:
                compiled.members.append(self._trace_tags(params, value))
                continue
            elif column in {"tags", SPAN_OWN_TAGS_COLUMN}:
                condition = self._span_tags(params, value)
            elif column in _TEXT_COLUMNS:
                condition = self._text(params, _TEXT_COLUMNS[column], operator, value)
            elif column in _NUMBER_COLUMNS:
                condition = self._number(
                    params, _NUMBER_COLUMNS[column], operator, value
                )
            elif column == "latency_ms":
                condition = self._whole_number(params, "duration_ms", operator, value)
            elif column == "end_time":
                low, high = _time_range(operator, value)
                condition = (
                    f"(end_ns >= {self._bind(params, low, 'Int64')} "
                    f"AND end_ns < {self._bind(params, high, 'Int64')})"
                )
                if operator in _NEGATED:
                    condition = f"(NOT {condition})"
            elif column == "trace_id":
                compiled.row.append(self._identity(params, column, operator, value))
                continue
            elif column == "session_id":
                condition = self._session(params, operator, value)
            elif column == "environment":
                values = value if isinstance(value, list) else [value]
                condition = self._identity(
                    params, "attributes['environment']", operator, values
                )
            elif column == "user_id" and self._end_user_ids is not None:
                condition = self._identity(
                    params,
                    "end_user_id",
                    operator,
                    list(self._end_user_ids(str(value))) or [""],
                )
                condition = f"(end_user_id != '' AND {condition})"
            else:
                raise ValueError(f"unsupported public filter {column!r}")
            if traces and column not in _ROOT_COLUMNS:
                compiled.members.append(
                    f"SELECT trace_id FROM spans WHERE {self._member_scope(params)} "
                    f"AND {condition}"
                )
            elif traces and str(config.get("col_type") or "").upper() == (
                "SPAN_ATTRIBUTE"
            ):
                # An attribute named like a column of the root is still an attribute.
                compiled.members.append(
                    f"SELECT trace_id FROM spans WHERE {self._member_scope(params)} "
                    f"AND {condition}"
                )
            else:
                compiled.row.append(condition)
        return compiled

    # -- pages of runs and traces --------------------------------------------------

    def public_time_slices(
        self, *, order: OrderSpec, keyset: tuple[Any, ...] | None
    ) -> list[TimeSlice | None]:
        """The parts of the window a page is read from, in page order.

        Only a span's parent says whether it is a root, and reading that costs
        time for every span of the part. So the hours next to the page's start
        are read first. Parts do not overlap and meet on whole hours. ``[None]``
        is the whole window: any other order needs every row.
        """
        low, high = self.window.start_ns, self.window.end_ns
        if order.expression != "start_time":
            return [None]
        if keyset is not None:
            hour = int(keyset[0]) // _HOUR * _HOUR
            if order.descending:
                high = min(high, hour + _HOUR)
            else:
                low = max(low, hour)
        if low >= high:
            return [None]
        slices: list[TimeSlice | None] = []
        for hours in _SLICE_HOURS:
            width = hours * _HOUR
            if order.descending:
                last_hour_end = ((high - 1) // _HOUR + 1) * _HOUR
                edge = max(low, last_hour_end - width)
                slices.append(TimeSlice(edge, high, True))
                high = edge
            else:
                edge = min(high, low // _HOUR * _HOUR + width)
                slices.append(TimeSlice(low, edge, True))
                low = edge
            if low == high:
                break
        else:
            slices.append(TimeSlice(low, high, False))
        return [None] if keyset is None and len(slices) == 1 else slices

    def _after(
        self,
        params: dict[str, Any],
        columns: Sequence[str],
        keyset: tuple[Any, ...] | None,
        *,
        descending: bool,
    ) -> list[str]:
        """The rows after ``keyset`` in the order of ``columns``."""
        if keyset is None:
            return []
        if len(keyset) != len(columns):
            raise ValueError("public keyset does not match the order tuple")
        comparator = "<" if descending else ">"
        bound = [
            self._bind(
                params,
                value,
                "String"
                if isinstance(value, str)
                else "Int64"
                if isinstance(value, int)
                else "Float64",
            )
            for value in keyset
        ]
        # (a, b) < (x, y), written so that the first column prunes.
        after = f"{columns[-1]} {comparator} {bound[-1]}"
        for column, value in zip(columns[-2::-1], bound[-2::-1], strict=True):
            after = (
                f"({column} {comparator} {value} OR ({column} = {value} AND {after}))"
            )
        return [f"{columns[0]} {comparator}= {bound[0]}", after]

    def build_page(
        self,
        *,
        order: OrderSpec,
        keyset: tuple[Any, ...] | None,
        limit: int,
        roots_only: bool,
        time_slice: TimeSlice | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """``(project_id, trace_id, span_id, start_ns, sort key)`` of the next
        ``limit`` spans, or of the next ``limit`` root spans. A trace's later
        roots are among those: the caller leaves them out."""
        params: dict[str, Any] = {}
        sort = _SPAN_SORT_SQL[order.expression]
        compiled = self._compile(params, traces=roots_only)
        columns = list(dict.fromkeys([sort, "start_ns", "trace_id", "span_id"]))
        keys = keyset
        if keyset is not None and sort == "start_ns":
            keys = keyset[1:]
        where = [self._scope(params), *self._in_window(params)]
        if time_slice is not None:
            where += self._in_part(params, time_slice.start_ns, time_slice.end_ns)
        if roots_only:
            where.append(ROOT_SQL)
        where += compiled.row
        where += [f"trace_id IN ({member})" for member in compiled.members]
        where += self._after(params, columns, keys, descending=order.descending)
        direction = "DESC" if order.descending else "ASC"
        return (
            f"SELECT project_id, trace_id, span_id, start_ns, {sort} FROM spans "  # noqa: S608
            f"WHERE {' AND '.join(where)} "
            f"ORDER BY {', '.join(f'{column} {direction}' for column in columns)} "
            f"LIMIT {int(limit)}",
            params,
        )

    # -- the traces a metric is about ------------------------------------------------

    def _matching_traces(self, params: dict[str, Any]) -> tuple[str, str]:
        """``(query, condition)``: the query gives ``(trace, first)`` for every
        trace with a live root in the window, ``first`` being ``(start_ns,
        duration_ms, passes)`` of its earliest one, and the condition keeps those
        that pass the filters."""
        compiled = self._compile(params, traces=True)
        passes = f"if({' AND '.join(compiled.row)}, 1, 0)" if compiled.row else "1"
        where = [self._scope(params), ROOT_SQL, *self._in_window(params)]
        query = (
            "SELECT root_trace, argMin(tuple(root_start, root_latency, root_passes), "
            "tuple(root_start, root_id)) AS first_root "
            "FROM (SELECT trace_id AS root_trace, start_ns AS root_start, "
            "span_id AS root_id, duration_ms AS root_latency, "
            f"{passes} AS root_passes FROM spans WHERE {' AND '.join(where)}) AS roots "
            "GROUP BY root_trace"
        )
        conditions = ["tupleElement(first_root, 3) = 1"]
        conditions += [f"root_trace IN ({member})" for member in compiled.members]
        return query, " AND ".join(conditions)

    def _runs_of_matching_traces(
        self, params: dict[str, Any], start_ns: int, end_ns: int
    ) -> list[str]:
        query, condition = self._matching_traces(params)
        return [
            self._scope(params),
            *self._in_window(params),
            *self._in_part(params, start_ns, end_ns),
            f"trace_id IN (SELECT root_trace FROM ({query}) AS matching "
            f"WHERE {condition})",
        ]

    def build_public_daily_traces(
        self, *, page_start: datetime, page_end: datetime
    ) -> tuple[str, dict[str, Any]]:
        """``(day, traces, p50, p95)`` for each UTC day of the page, a day as its
        number since 1970. A trace counts on the day of its earliest root in the
        whole window. A percentile is the value at rank ``floor(level * n)``."""
        params: dict[str, Any] = {}
        query, condition = self._matching_traces(params)
        params["part_start"] = to_ns(page_start)
        params["part_end"] = to_ns(page_end)
        return (
            f"SELECT intDiv(tupleElement(first_root, 1), {_DAY}) AS day, count(), "  # noqa: S608
            "quantileExact(0.5)(tupleElement(first_root, 2)), "
            "quantileExact(0.95)(tupleElement(first_root, 2)) "
            f"FROM ({query}) AS matching WHERE {condition} "
            "AND tupleElement(first_root, 1) >= {part_start:Int64} "
            "AND tupleElement(first_root, 1) < {part_end:Int64} GROUP BY day",
            params,
        )

    def build_public_daily_usage(
        self, *, page_start: datetime, page_end: datetime
    ) -> tuple[str, dict[str, Any]]:
        """``(day, model, runs, cost, input tokens, output tokens)`` for each UTC
        day of the page, over every run of the matching traces. A run counts on
        its own day."""
        params: dict[str, Any] = {}
        where = self._runs_of_matching_traces(
            params, to_ns(page_start), to_ns(page_end)
        )
        return (
            "SELECT toStartOfDay(start_time) AS day, model, count(), "
            f"sumIf(cost_usd, {_ADDITIVE_SQL}), "
            f"sumIf(input_tokens, {_ADDITIVE_SQL}), "
            f"sumIf(output_tokens, {_ADDITIVE_SQL}) "
            f"FROM spans WHERE {' AND '.join(where)} GROUP BY day, model",  # noqa: S608
            params,
        )

    # -- metrics by group --------------------------------------------------------------

    _BUCKET_SQL = {
        "hour": "toStartOfHour(start_time)",
        "day": "toStartOfDay(start_time)",
        "none": "0",
    }
    # ``''`` is "no value". A run without an environment is stored as "default".
    _GROUP_SQL = {
        "model": "model",
        "environment": "attributes['environment']",
        "release": "attributes['release']",
        "end_user": "end_user_id",
    }
    # Aggregates of ``build_public_metrics``, in the order ``service`` reads them.
    METRIC_COLUMNS = (
        "trace_count",
        "span_count",
        "error_count",
        "cost",
        "priced_runs",
        "input_tokens",
        "runs_with_input",
        "output_tokens",
        "runs_with_output",
        "p50_latency_ms",
        "p95_latency_ms",
    )
    _METRICS_SQL = ", ".join(
        (
            "uniqExact(trace_id)",
            "count()",
            "countIf(status = 'ERROR')",
            f"sumIf(cost_usd, {_ADDITIVE_SQL}) AS group_cost",
            f"countIf({_ADDITIVE_SQL} AND cost_usd > 0)",
            f"sumIf(input_tokens, {_ADDITIVE_SQL})",
            f"countIf({_ADDITIVE_SQL} AND input_tokens > 0)",
            f"sumIf(output_tokens, {_ADDITIVE_SQL})",
            f"countIf({_ADDITIVE_SQL} AND output_tokens > 0)",
            "quantileExact(0.5)(duration_ms)",
            "quantileExact(0.95)(duration_ms)",
        )
    )

    def _group(
        self, params: dict[str, Any], group: str | None, group_key: str | None
    ) -> str:
        if group is None:
            return "''"
        if group == "attribute":
            params["group_key"] = str(group_key)
            return "attributes[{group_key:String}]"
        return self._GROUP_SQL[group]

    def build_public_metrics(
        self,
        *,
        start: datetime,
        end: datetime,
        interval: str,
        group: str | None,
        group_key: str | None,
        groups: Sequence[Any] | None,
        limit: int,
        merged: Mapping[str, Sequence[str]] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """``(group, bucket, *METRIC_COLUMNS)`` over the runs of the matching
        traces that started in ``[start, end)``.

        ``groups`` limits the read to those group values, None among them for the
        runs without one. Without it the ``limit`` groups with the highest cost
        come back, then by value. ``merged`` gives several values of ``groups``
        one name: ``{name: its values}``.
        """
        params: dict[str, Any] = {}
        where = self._runs_of_matching_traces(params, to_ns(start), to_ns(end))
        value = self._group(params, group, group_key)
        shown = value
        if merged:
            arms = [
                f"{value} IN {self._bind(params, list(values), 'Array(String)')}, "
                f"{self._bind(params, name, 'String')}"
                for name, values in merged.items()
            ]
            shown = f"multiIf({', '.join(arms)}, {value})"
        if groups is not None and group is not None:
            named = [group_text(item) for item in groups if item not in (None, "")]
            arms = [f"{value} IN {self._bind(params, named, 'Array(String)')}"]
            if len(named) < len(groups):
                arms.append(f"{value} IS NULL OR {value} = ''")
            where.append(f"({' OR '.join(arms)})")
        tail = (
            f"ORDER BY group_cost DESC, group_value LIMIT {int(limit)}"
            if groups is None
            else f"LIMIT {int(limit)}"
        )
        return (
            f"SELECT {shown} AS group_value, {self._BUCKET_SQL[interval]} AS bucket, "  # noqa: S608
            f"{self._METRICS_SQL} FROM spans WHERE {' AND '.join(where)} "
            f"GROUP BY group_value, bucket {tail}",
            params,
        )

    # -- threads -------------------------------------------------------------------------

    THREAD_COLUMNS = (
        "session_id",
        "session_start",
        "session_end",
        "latency_ms",
        "trace_count",
        "run_count",
        "error_count",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cost",
    )
    # The runs of one trace under one stored session id. Grouped before the ids
    # are merged: a join on ``spans`` itself reads every span whole.
    _THREAD_PARTS_SQL = ", ".join(
        (
            "trace_session_id AS part_session",
            "trace_id AS part_trace",
            "min(start_ns) AS part_start",
            "max(ifNull(end_ns, start_ns)) AS part_end",
            "count() AS part_runs",
            "countIf(status = 'ERROR') AS part_errors",
            f"sumIf(input_tokens, {_ADDITIVE_SQL}) AS part_prompt_tokens",
            f"sumIf(output_tokens, {_ADDITIVE_SQL}) AS part_completion_tokens",
            f"sumIf(total_tokens, {_ADDITIVE_SQL}) AS part_total_tokens",
            f"sumIf(cost_usd, {_ADDITIVE_SQL}) AS part_cost",
        )
    )
    # Rounded: a sum of floats depends on their order, and a page goes on after
    # the cost of the last row of the one before.
    _THREADS_SQL = ", ".join(
        (
            "min(part_start) AS session_start",
            "max(part_end) AS session_end",
            "uniqExact(part_trace) AS trace_count",
            "sum(part_runs) AS run_count",
            "sum(part_errors) AS error_count",
            "sum(part_prompt_tokens) AS prompt_tokens",
            "sum(part_completion_tokens) AS completion_tokens",
            "sum(part_total_tokens) AS total_tokens",
            "round(sum(part_cost), 12) AS cost",
        )
    )
    # Column of a session filter -> column of the thread.
    _THREAD_FILTERS = {
        "duration": "latency_ms",
        "total_cost": "cost",
        "total_tokens": "total_tokens",
        "traces_count": "trace_count",
    }

    def _threads(
        self,
        where: Iterable[str],
        thread_where: Iterable[str],
        *,
        session: str | None = None,
    ) -> str:
        """The sessions of the spans that meet ``where``, a merged one as one row
        with its surviving id. ``session`` says instead that all those spans are
        of one session, and is the id to show for it."""
        columns = ", ".join(
            f"intDiv(session_end - session_start, {_US * 1000}) AS latency_ms"
            if name == "latency_ms"
            else name
            for name in self.THREAD_COLUMNS
        )
        parts = (
            f"SELECT {self._THREAD_PARTS_SQL} FROM spans "  # noqa: S608
            f"WHERE {' AND '.join(where)} AND trace_session_id != '' "
            "GROUP BY part_session, part_trace"
        )
        merged = ""
        if session is None:
            session = "ifNull(merged.survivor, parts.part_session)"
            survivors = survivor_map_sql(
                SESSION_REMAP, "project_id = {project_id:String}"
            )
            merged = f"LEFT JOIN {survivors} AS merged ON merged.any_id = parts.part_session "
        inner = (
            f"SELECT {session} AS session_id, {self._THREADS_SQL} "
            f"FROM ({parts}) AS parts {merged}GROUP BY session_id"
        )
        return (
            f"SELECT {', '.join(self.THREAD_COLUMNS)} FROM "  # noqa: S608
            f"(SELECT {columns} FROM ({inner}) AS sessions) AS threads "
            f"WHERE {' AND '.join(['1 = 1', *thread_where])}"
        )

    def build_public_threads_page(
        self, *, order: OrderSpec, keyset: tuple[Any, ...] | None, limit: int
    ) -> tuple[str, dict[str, Any]]:
        """The next ``limit`` sessions with a run in the window, with numbers over
        their runs in it."""
        params: dict[str, Any] = {}
        where = [self._scope(params), *self._in_window(params)]
        threads = []
        for item in self.filters:
            if _is_window_item(item):
                continue
            column, config = item["column_id"], item["filter_config"]
            operator, value = config["filter_op"], config.get("filter_value")
            if column == "session_id":
                where.append(self._session(params, operator, value))
                continue
            if column not in self._THREAD_FILTERS or operator not in _COMPARATORS:
                raise ValueError(f"unsupported public thread filter {column!r}")
            threads.append(
                self._number(params, self._THREAD_FILTERS[column], operator, value)
            )
        sort = _THREAD_SORT_SQL[order.expression]
        columns = (sort, "session_id")
        threads += self._after(params, columns, keyset, descending=order.descending)
        direction = "DESC" if order.descending else "ASC"
        return (
            f"{self._threads(where, threads)} "
            f"ORDER BY {sort} {direction}, session_id {direction} LIMIT {int(limit)}",
            params,
        )

    def build_public_thread(self, session_id: str) -> tuple[str, dict[str, Any]]:
        """One session, over all its live runs, by the id it was asked for."""
        params: dict[str, Any] = {}
        where = [self._scope(params), self._session(params, "equals", session_id)]
        shown = self._bind(params, stored_id(session_id), "String")
        return self._threads(where, (), session=shown), params


__all__ = [
    "PublicObserveQueryBuilder",
    "TimeSlice",
    "Window",
    "group_text",
    "request_window",
]
