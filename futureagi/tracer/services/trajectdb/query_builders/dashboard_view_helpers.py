"""The statements behind dashboard widgets and monitors, and their response shape.

``DashboardQueryBuilder`` (traces), ``DatasetQueryBuilder`` and
``SimulationQueryBuilder`` turn a widget's ``query_config`` into one statement
per metric and format the rows into the API response.
``MonitorMetricsQueryBuilder`` builds the statements of a monitor check.
``read_rows`` runs a statement and gives its times as UTC datetimes.

Rules every statement here keeps:

* A value, an attribute key or a name that came from a user is a bound
  parameter (``Bind``). None is ever written into the text: TrajectDB reads a
  backslash as an escape, so doubling quotes does not make a literal safe.
* Every read of ``spans`` names its projects. The mirrored ``pg_*`` tables have
  no project, so a read of one is scoped by the workspace or the organization,
  or by ids the caller authorized in PostgreSQL. A builder without a scope
  refuses to build.
* A metric that cannot be answered as asked raises
  ``InvalidMetricCombinationError``. It is never answered as something else.

What TrajectDB 1.14.2 does that the statements are written around:

* Only the newest version of a span exists and a deleted one is gone, so
  nothing here collapses versions. ``is_deleted = 0`` must stay bare: a
  function around it reads every span whole.
* A root's ``parent_span_id`` is NULL, and so is a missing attribute. ``!=``
  and ``NOT IN`` on NULL match nothing.
* An unknown column reads as NULL without an error, so every column named here
  is one the schema pack declares, or one the mirror adds (``config``).
* Times come back as epoch nanoseconds, and bucketing by plain division is
  several times faster than ``toStartOfDay``.
* A whole-window row is a second branch of a ``UNION ALL``: there are no
  grouping sets, and percentiles of buckets cannot be merged.
* Reading ``parent_span_id``, or a function of a column next to ``FROM spans``
  in a relation that is joined, reads every span whole: 4 s for 200,000 spans
  instead of 0.3 s. So a joined relation reads plain columns and everything is
  computed outside it, and roots are found by their mark (``root_ids_sql``).
* ``trace_id IN (a set)`` next to rows that are not grouped walks the set for
  every row. The set is joined instead.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from itertools import product
from time import monotonic
from typing import Any, Final
from uuid import UUID
from zoneinfo import ZoneInfo

import structlog
from django.conf import settings

from tfc.constants.api_calls import FIX_CHECK_RUN_EVAL_SOURCE
from tracer.constants.dashboard import (
    DASHBOARD_NUMERIC_ONLY_AGGREGATIONS,
    annotation_breakdown_error,
    text_annotation_aggregation_error,
)
from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.eval_expressions import (
    EVAL_FALSY_OUTPUTS,
    EVAL_NUMERIC_OUTPUT_PATTERN,
    EVAL_TRUTHY_OUTPUTS,
    eval_has_structured_score,
    eval_output_presence_expr,
    sql_str_set,
)
from tracer.services.trajectdb.query_builders.filters import (
    ROOT_MARK_SQL,
    TAGS_MARK_SQL,
    root_arms,
    tag_patterns,
    union_sql,
    unmarked_sql,
)
from tracer.services.trajectdb.query_builders.merged_ids import (
    SESSION_REMAP,
    USER_REMAP,
    has_id_sql,
    stored_id,
    survivor_map_sql,
)
from tracer.services.trajectdb.query_builders.why_events import (
    DAY_NS,
    HOUR_NS,
    ResultTooLarge,
    from_ns,
    to_ns,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.utils.attribute_suggestion_contract import validate_exact_attribute_key
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE, reserved_value_key

logger = structlog.get_logger(__name__)

Statement = tuple[str, dict[str, Any]]
Row = dict[str, Any]

NIL_UUID: Final = "00000000-0000-0000-0000-000000000000"
MINUTE_NS: Final = 60_000_000_000
# 1970-01-01 was a Thursday; the Monday before it is three days earlier.
_MONDAY_OFFSET_NS: Final = 3 * DAY_NS

DASHBOARD_QUERY_METADATA_FIELDS = (
    "query_complete",
    "query_status",
    "query_sampled",
    "query_error_code",
    "query_sampling_strategy",
    "query_sampling_interval_seconds",
    "query_sample_limit",
    "query_sample_per_bucket",
)


class InvalidMetricCombinationError(ValueError):
    """A metric that cannot be computed as asked, e.g. the average of a text
    attribute. The message is shown to the user on the widget."""


# -- running a statement -------------------------------------------------------------


def read_rows(
    sql: str,
    params: Mapping[str, Any] | None = None,
    *,
    service: TrajectDbQueryService | None = None,
    deadline: ReadDeadline | None = None,
    timeout_ms: int | None = None,
    max_rows: int | None = None,
    time_columns: Sequence[str] = ("time_bucket", "timestamp"),
) -> list[Row]:
    """The rows of one statement, with ``time_columns`` as UTC datetimes.

    More than ``max_rows`` rows raise ``ResultTooLarge``, which a caller
    handles like a read that ran out of time. A cut-off result is never
    returned as if it were whole.
    """
    result = (service or TrajectDbQueryService()).execute(
        sql, params, deadline=deadline, timeout_ms=timeout_ms
    )
    rows = result.as_dicts()
    if max_rows is not None and len(rows) > max_rows:
        raise ResultTooLarge(f"the read returned more than {max_rows} rows")
    for row in rows:
        for column in time_columns:
            if isinstance(row.get(column), int):
                row[column] = from_ns(row[column])
    return rows


class Bind:
    """Collects parameters: ``bind(value, "String")`` gives its placeholder."""

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        self.params: dict[str, Any] = params if params is not None else {}

    def __call__(self, value: Any, kind: str = "String", hint: str = "v") -> str:
        name = f"{hint}_{len(self.params)}"
        self.params[name] = value
        return f"{{{name}:{kind}}}"

    def named(self, name: str, value: Any, kind: str = "String") -> str:
        """A parameter that several places of a statement share."""
        self.params[name] = value
        return f"{{{name}:{kind}}}"

    def text(self, value: Any) -> str:
        return self(str(value))

    def number(self, value: Any) -> str:
        return self(float(value), "Float64")

    def texts(self, values: Iterable[Any]) -> str:
        return self([str(value) for value in values], "Array(String)")

    def numbers(self, values: Iterable[Any]) -> str:
        return self([float(value) for value in values], "Array(Float64)")


def validate_attribute_key(key: Any) -> str:
    """``key`` as it was sent; it is only ever bound. Keys that hold skill file
    evidence are refused: grouping by one would give its values away."""
    try:
        validated = validate_exact_attribute_key(key)
    except ValueError as exc:
        raise InvalidMetricCombinationError(str(exc)) from exc
    if reserved_value_key(validated):
        raise InvalidMetricCombinationError(RESERVED_KEY_MESSAGE)
    return validated


# -- time ------------------------------------------------------------------------------

PRESET_RANGES: dict[str, timedelta | None] = {
    "30m": timedelta(minutes=30),
    "6h": timedelta(hours=6),
    "today": None,
    "yesterday": None,
    "7D": timedelta(days=7),
    "30D": timedelta(days=30),
    "3M": timedelta(days=90),
    "6M": timedelta(days=180),
    "12M": timedelta(days=365),
}
# Presets that cover a calendar day rather than a rolling span.
CALENDAR_PRESETS: tuple[str, ...] = ("today", "yesterday")
GRANULARITIES: tuple[str, ...] = ("minute", "hour", "day", "week", "month", "year")
_COARSE_INTERVALS = frozenset({"week", "month", "year"})


def calendar_preset_day(
    preset: str, tz_name: str | None, now: datetime
) -> tuple[datetime, datetime]:
    """UTC bounds of the whole local day ``today`` or ``yesterday`` names. It
    ends 1 µs before the next local midnight, so a DST day has 23 or 25 h."""
    local_now = now.astimezone(ZoneInfo(tz_name or "UTC"))
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    if preset != "today":
        day_start -= timedelta(days=1)
    next_start = day_start + timedelta(days=1)
    return (
        day_start.astimezone(UTC),
        next_start.astimezone(UTC) - timedelta(microseconds=1),
    )


def resolve_calendar_preset(
    preset: str, tz_name: str | None, now: datetime
) -> tuple[datetime, datetime]:
    """UTC bounds of ``today`` (up to ``now``) or the whole of ``yesterday``."""
    start, end = calendar_preset_day(preset, tz_name, now)
    return (start, now) if preset == "today" else (start, end)


def long_window_interval(interval: str, start: datetime, end: datetime) -> str:
    """Weekly buckets past the long-window limit, unless already coarser."""
    limit = timedelta(days=settings.DASHBOARD_WEEKLY_AGGREGATION_AFTER_DAYS)
    if interval not in _COARSE_INTERVALS and end - start > limit:
        return "week"
    return interval


def parse_datetime(value: Any) -> datetime:
    """An aware UTC datetime; an unreadable value is now, as it always was."""
    parsed: datetime | None = value if isinstance(value, datetime) else None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
    if parsed is None:
        return datetime.now(UTC)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def resolve_time_range(config: Mapping[str, Any]) -> tuple[datetime, datetime]:
    """The window of a ``query_config``: custom bounds, a preset, or 30 days."""
    chosen = config.get("time_range") or config.get("timeRange") or {}
    start, end = chosen.get("custom_start"), chosen.get("custom_end")
    if start and end:
        return parse_datetime(start), parse_datetime(end)
    now = datetime.now(UTC)
    preset = chosen.get("preset")
    if preset in CALENDAR_PRESETS:
        return resolve_calendar_preset(preset, chosen.get("timezone"), now)
    return now - (PRESET_RANGES.get(preset) or timedelta(days=30)), now


def generate_time_buckets(
    start: datetime, end: datetime, granularity: str, *, limit: int | None = None
) -> list[str]:
    """ISO start of every bucket that touches ``[start, end)``, the ones without
    data included. Stops after ``limit + 1``, so a caller can tell too many."""
    midnight = {"hour": 0, "minute": 0, "second": 0, "microsecond": 0}
    if granularity == "minute":
        current, step = start.replace(second=0, microsecond=0), timedelta(minutes=1)
    elif granularity == "hour":
        current = start.replace(minute=0, second=0, microsecond=0)
        step = timedelta(hours=1)
    elif granularity == "week":
        monday = start - timedelta(days=start.weekday())
        current, step = monday.replace(**midnight), timedelta(weeks=1)
    elif granularity == "month":
        current, step = start.replace(day=1, **midnight), None
    elif granularity == "year":
        current, step = start.replace(month=1, day=1, **midnight), None
    else:
        current, step = start.replace(**midnight), timedelta(days=1)

    buckets: list[str] = []
    while current < end and (limit is None or len(buckets) <= limit):
        buckets.append(current.isoformat())
        if step is not None:
            current += step
        elif granularity == "year" or current.month == 12:
            current = current.replace(
                year=current.year + 1,
                month=1 if granularity == "month" else current.month,
            )
        else:
            current = current.replace(month=current.month + 1)
    return buckets


def bucket_sql(granularity: str, column: str, start: datetime, end: datetime) -> str:
    """The UTC start of ``column``'s bucket, in epoch nanoseconds.

    Months and years have no fixed length, so their starts inside the window
    are written out; ``column`` must be bounded to ``[start, end)``.
    """
    step = {"minute": MINUTE_NS, "hour": HOUR_NS}.get(granularity)
    if step is None and granularity == "week":
        week, shift = 7 * DAY_NS, _MONDAY_OFFSET_NS
        return f"intDiv({column} + {shift}, {week}) * {week} - {shift}"
    if granularity in ("month", "year"):
        starts = [
            to_ns(datetime.fromisoformat(value))
            for value in generate_time_buckets(
                start.astimezone(UTC), end.astimezone(UTC), granularity
            )
        ]
        if len(starts) < 2:
            # A constant alone is not a group key everywhere.
            return f"{column} - {column} + {starts[0] if starts else 0}"
        branches = ", ".join(
            f"{column} < {following}, {begin}"
            for begin, following in zip(starts, starts[1:], strict=False)
        )
        return f"multiIf({branches}, {starts[-1]})"
    step = step or DAY_NS
    return f"intDiv({column}, {step}) * {step}"


# -- aggregations -----------------------------------------------------------------------

AGGREGATIONS: dict[str, str] = {
    "avg": "avg({col})",
    "median": "quantileExact(0.5)({col})",
    "max": "max({col})",
    "min": "min({col})",
    "p25": "quantileExact(0.25)({col})",
    "p50": "quantileExact(0.5)({col})",
    "p75": "quantileExact(0.75)({col})",
    "p90": "quantileExact(0.9)({col})",
    "p95": "quantileExact(0.95)({col})",
    "p99": "quantileExact(0.99)({col})",
    "count": "count()",
    "count_distinct": "uniqExact({col})",
    "sum": "sum({col})",
}
# Streaming DdSketch quantiles used by trace dashboard queries above
# ``DashboardQueryBuilder._EXACT_QUANTILE_ROW_LIMIT`` to avoid the 32 MiB
# exact-quantile sort/spill cliff at 10M-50M spans while keeping small and
# medium windows bit-exact.
_APPROX_QUANTILES: Final[dict[str, str]] = {
    "median": "quantile(0.5)({col})",
    "p25": "quantile(0.25)({col})",
    "p50": "quantile(0.5)({col})",
    "p75": "quantile(0.75)({col})",
    "p90": "quantile(0.9)({col})",
    "p95": "quantile(0.95)({col})",
    "p99": "quantile(0.99)({col})",
}
AVERAGING_AGGREGATIONS = frozenset(
    {"avg", "median", "p25", "p50", "p75", "p90", "p95", "p99"}
)


def aggregate_sql(aggregation: str, column: str) -> str:
    return AGGREGATIONS.get(aggregation, AGGREGATIONS["avg"]).format(col=column)


def rescale_rate_to_percent(expression: str, aggregation: str) -> str:
    """The average of a 0/1 indicator as a percentage. A sum or a count of one
    keeps its meaning: how many rows it is set on."""
    if aggregation in AVERAGING_AGGREGATIONS:
        return f"({expression}) * 100"
    return expression


# -- filter values ----------------------------------------------------------------------

_COMPARISONS = {
    "less_than": "<",
    "greater_than": ">",
    "equal_to": "=",
    "not_equal_to": "!=",
    "greater_than_or_equal": ">=",
    "less_than_or_equal": "<=",
}
_NEGATED = {
    "not_equal_to": "equal_to",
    "not_contains": "contains",
    "str_not_contains": "str_contains",
    "not_between": "between",
}
# The list endpoints' operator names -> the dashboard's own.
_OPERATOR_ALIASES = {
    "equals": "equal_to",
    "not_equals": "not_equal_to",
    "in": "contains",
    "not_in": "not_contains",
    "is_null": "is_not_set",
    "is_not_null": "is_set",
}
_PRESENCE_OPERATORS = ("is_set", "is_not_set")
_RANGE_OPERATORS = ("between", "not_between")


def _is_blank(value: Any) -> bool:
    return value is None or value == "" or value == []


def _number(value: Any, column: str, operator: str) -> float:
    try:
        number = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError, OverflowError):
        number = math.nan
    if not math.isfinite(number):
        raise InvalidMetricCombinationError(
            f"'{column}' holds numbers, so '{operator}' needs a finite numeric value."
        )
    return number


def _pair(value: Any) -> tuple[Any, Any]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise InvalidMetricCombinationError("Range filters require two values")
    return value[0], value[1]


def text_predicate(bind: Bind, expression: str, operator: str, value: Any) -> str:
    """``expression`` (text, never NULL) against ``value``, by exact case.
    ``contains`` is membership of a list and ``str_contains`` a substring."""
    if operator == "is_set":
        return f"{expression} != ''"
    if operator == "is_not_set":
        return f"{expression} = ''"
    positive = _NEGATED.get(operator, operator)
    if positive == "between":
        low, high = _pair(value)
        clause = f"{expression} BETWEEN {bind.text(low)} AND {bind.text(high)}"
    elif positive == "contains":
        values = value if isinstance(value, (list, tuple)) else [value]
        clause = f"{expression} IN {bind.texts(values)}"
    elif positive == "str_contains":
        clause = (
            f"position({expression}, {bind.text('' if value is None else value)}) > 0"
        )
    elif positive in _COMPARISONS:
        clause = f"{expression} {_COMPARISONS[positive]} {bind.text(value)}"
    else:
        raise InvalidMetricCombinationError(
            f"Unsupported dashboard filter operation: {operator}"
        )
    return clause if positive == operator else f"NOT ({clause})"


def number_predicate(
    bind: Bind, expression: str, operator: str, value: Any, column: str
) -> str:
    """``expression`` (a number, NULL for none) against ``value``. A row without
    a number matches no comparison, a negated one included."""
    if operator == "is_set":
        return f"{expression} IS NOT NULL"
    if operator == "is_not_set":
        return f"{expression} IS NULL"
    if operator == "is_numeric":
        return f"{expression} != 0"
    if operator == "is_not_numeric":
        return f"{expression} = 0"
    if operator in _RANGE_OPERATORS:
        low, high = (_number(item, column, operator) for item in _pair(value))
        negation = "NOT " if operator == "not_between" else ""
        return (
            f"{expression} {negation}BETWEEN {bind.number(low)} AND {bind.number(high)}"
        )
    if operator in ("contains", "not_contains"):
        values = value if isinstance(value, (list, tuple)) else [value]
        listed = bind.numbers(_number(item, column, operator) for item in values)
        negation = "NOT " if operator == "not_contains" else ""
        return f"{expression} {negation}IN {listed}"
    if operator in _COMPARISONS:
        number = bind.number(_number(value, column, operator))
        return f"{expression} {_COMPARISONS[operator]} {number}"
    raise InvalidMetricCombinationError(
        f"'{column}' holds numbers, so '{operator}' cannot be applied to it. "
        "Use a comparison or a range operator."
    )


# -- span attribute filters ---------------------------------------------------------------

_TEXT_ATTRIBUTE_OPS = {"contains", "not_contains", "starts_with", "ends_with"}
_ATTRIBUTE_COMPARISONS = {
    "greater_than": ">",
    "greater_than_or_equal": ">=",
    "less_than": "<",
    "less_than_or_equal": "<=",
}
_JSON_NUMBERS = "('Int64', 'UInt64', 'Double')"


def _json_scalar_matches(bind: Bind, item: str, value: Any) -> str:
    """Whether the raw JSON ``item`` is the scalar ``value``, type included."""
    if isinstance(value, bool):
        return (
            f"(JSONType({item}) = 'Bool' AND {item} = '{'true' if value else 'false'}')"
        )
    if isinstance(value, (int, float)):
        return (
            f"(JSONType({item}) IN {_JSON_NUMBERS} "
            f"AND JSONExtract({item}, 'Float64') = {bind.number(value)})"
        )
    if isinstance(value, str) and value:
        return (
            f"(JSONType({item}) = 'String' "
            f"AND JSONExtract({item}, 'String') = {bind.text(value)})"
        )
    raise InvalidMetricCombinationError("Filter members must be plain JSON values")


def _structured_attribute_predicate(
    bind: Bind, key: str, kind: str, operator: str, value: Any
) -> str:
    """A list or object attribute: these are kept as JSON in the overflow."""
    bound = bind.text(key)
    # The server keeps the column among the attributes too, where a scan reads
    # it 60 times faster (1.14.2).
    extra = "ifNull(attributes['attributes_extra'], '{}')"
    held = f"JSONType({extra}, {bound}) = '{'Array' if kind == 'array' else 'Object'}'"
    if operator == "is_null":
        return f"NOT ({held})"
    if operator == "is_not_null":
        return held
    negated = operator in ("not_contains", "not_equals")
    if kind == "array":
        if operator not in ("contains", "not_contains") or not (
            isinstance(value, list) and value
        ):
            raise InvalidMetricCombinationError(
                "A list attribute can only be filtered by the values it contains."
            )
        members = " OR ".join(_json_scalar_matches(bind, "item", v) for v in value)
        core = f"arrayExists(item -> {members}, JSONExtractArrayRaw({extra}, {bound}))"
    else:
        if operator not in ("contains", "not_contains", "equals", "not_equals") or not (
            isinstance(value, Mapping) and value
        ):
            raise InvalidMetricCombinationError(
                "An object attribute can only be compared with an object."
            )
        core = " AND ".join(
            _json_scalar_matches(
                bind,
                f"JSONExtractRaw({extra}, {bound}, {bind.text(name)})",
                member,
            )
            for name, member in value.items()
        )
        if operator in ("equals", "not_equals"):
            size = f"JSONLength(JSONExtractRaw({extra}, {bound}))"
            core = f"{size} = {len(value)} AND {core}"
    return f"({held} AND {'NOT ' if negated else ''}({core}))"


def span_attribute_predicate(bind: Bind, item: Mapping[str, Any]) -> str:
    """The predicate on one span row for a canonical attribute filter.

    Text compares without its case, as the span lists compare it. A span
    without the attribute matches ``is_null`` only, never a negated comparison.
    """
    config = item.get("filter_config") or item.get("filterConfig") or {}
    key = validate_attribute_key(item.get("column_id") or item.get("columnId"))
    operator = str(config.get("filter_op") or config.get("filterOp") or "equals")
    value = config.get("filter_value", config.get("filterValue"))
    kind = str(config.get("filter_type") or config.get("filterType") or "text").lower()
    if kind == "json":
        kind = "map" if isinstance(value, Mapping) else "array"
    if kind in ("array", "map"):
        return _structured_attribute_predicate(bind, key, kind, operator, value)

    held = f"attributes[{bind.text(key)}]"
    if operator == "is_null":
        return f"{held} IS NULL"
    if operator == "is_not_null":
        return f"{held} IS NOT NULL"
    if operator in ("in", "not_in") and not (isinstance(value, list) and value):
        raise InvalidMetricCombinationError(f"'{key}' needs at least one value.")

    if kind == "boolean":
        if not isinstance(value, bool) or operator not in ("equals", "not_equals"):
            raise InvalidMetricCombinationError(f"'{key}' needs true or false.")
        wanted = value if operator == "equals" else not value
        return f"{held} = {'true' if wanted else 'false'}"
    if kind == "number":
        internal = _OPERATOR_ALIASES.get(operator, operator)
        return number_predicate(bind, held, internal, value, key)
    if operator in _TEXT_ATTRIBUTE_OPS:
        if not isinstance(value, str) or not value:
            raise InvalidMetricCombinationError(f"'{key}' needs a text value.")
        folded, needle = f"lowerUTF8({held})", bind.text(value.lower())
        clause = {
            "starts_with": f"startsWith({folded}, {needle})",
            "ends_with": f"endsWith({folded}, {needle})",
        }.get(operator, f"position({folded}, {needle}) > 0")
        if operator == "not_contains":
            return f"({held} IS NOT NULL AND NOT ({clause}))"
        return clause
    if operator in ("equals", "not_equals"):
        sign = "=" if operator == "equals" else "!="
        return f"lowerUTF8({held}) {sign} {bind.text(str(value).lower())}"
    if operator in ("in", "not_in"):
        negation = "NOT " if operator == "not_in" else ""
        listed = bind.texts(str(member).lower() for member in value)
        return f"lowerUTF8({held}) {negation}IN {listed}"
    if operator in _RANGE_OPERATORS:
        low, high = _pair(value)
        negation = "NOT " if operator == "not_between" else ""
        return f"{held} {negation}BETWEEN {bind.text(low)} AND {bind.text(high)}"
    if operator in _ATTRIBUTE_COMPARISONS:
        return f"{held} {_ATTRIBUTE_COMPARISONS[operator]} {bind.text(value)}"
    raise InvalidMetricCombinationError(f"Unsupported attribute filter: {operator}")


# -- series ------------------------------------------------------------------------------


def _finite_rounded(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, 6) if math.isfinite(value) else None
    return value


def _rank_value(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def rank_series(
    series: dict[str, dict[str, Any]],
    period_values: Mapping[str, Any] | None = None,
    last: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Largest first, by the whole-window value when there is one and else by the
    sum of the buckets. The series named ``last`` goes last."""

    def rank(item: tuple[str, dict[str, Any]]) -> tuple[bool, float]:
        name, values = item
        whole = _rank_value(period_values.get(name)) if period_values else None
        if whole is None:
            whole = float(sum(v for v in values.values() if v is not None))
        return name != last, whole

    return dict(sorted(series.items(), key=rank, reverse=True))


def rank_and_cap_series(
    series: dict[str, dict[str, Any]], period_values: Mapping[str, Any] | None = None
) -> tuple[dict[str, dict[str, Any]], int]:
    """The ranked series up to the configured maximum, and how many there were.
    A result without a breakdown is the one series ``total``."""
    if set(series) == {"total"}:
        return series, 1
    ranked = list(rank_series(series, period_values).items())
    return dict(ranked[: settings.DASHBOARD_BREAKDOWN_MAX_SERIES]), len(series)


def _bucket_key(value: Any) -> Any:
    if isinstance(value, int) and not isinstance(value, bool):
        value = from_ns(value)
    if isinstance(value, datetime):
        value = value.replace(tzinfo=UTC) if value.tzinfo is None else value
        return value.isoformat()
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC).isoformat()
    return value


def _filled(values: Mapping[str, Any], buckets: Sequence[str]) -> list[Row]:
    """A point per bucket. No data is None, which a chart tells from a zero."""
    return [{"timestamp": bucket, "value": values.get(bucket)} for bucket in buckets]


def _place_once(values: dict[str, Any], key: Any, value: Any) -> None:
    """Puts ``value`` at ``key``. Two rows for one place are two groups under one
    name: an average or a quantile of them cannot be told, so neither is shown,
    whatever order they came in."""
    values[key] = None if key in values else value


class WidgetQueryBuilder:
    """What the three widget builders share: the config and the response shape."""

    UNITS: Mapping[str, str] = {}

    def __init__(self, query_config: Mapping[str, Any]) -> None:
        self.config = query_config
        self.organization_id = str(query_config.get("organization_id") or "")
        self.workspace_id = str(query_config.get("workspace_id") or "")
        self.granularity = query_config.get("granularity", "day")
        self.metrics = query_config.get("metrics", [])
        self.global_filters = query_config.get("filters", [])
        self.breakdowns = query_config.get("breakdowns", [])

    def parse_time_range(self) -> tuple[datetime, datetime]:
        return resolve_time_range(self.config)

    def metric_info(self, metric: Mapping[str, Any]) -> Row:
        return {
            "id": metric.get("id", ""),
            "name": metric.get("display_name")
            or metric.get("displayName")
            or metric.get("name", ""),
            "type": metric.get("type", "system_metric"),
            "aggregation": metric.get("aggregation", "avg"),
        }

    def build_metric_query(self, metric: Mapping[str, Any]) -> Statement:
        raise NotImplementedError

    def build_all_queries(self) -> list[tuple[str, dict[str, Any], Row]]:
        return [
            (*self.build_metric_query(metric), self.metric_info(metric))
            for metric in self.metrics
        ]

    def _format_breakdown_label(self, raw_value: Any) -> str:
        """Canonicalize single numeric custom-attribute labels to Float64 text.

        Only what ``canonical_number_sql`` has made one group: Python also reads
        ``1_0`` and the digits of other scripts as numbers, the server does not."""
        if (
            len(self.breakdowns) == 1
            and self.breakdowns[0].get("type") == "custom_attribute"
            and self.breakdowns[0].get("attribute_type") == "number"
            and not isinstance(raw_value, bool)
            and (
                isinstance(raw_value, (int, float))
                or (
                    isinstance(raw_value, str)
                    and raw_value.isascii()
                    and "_" not in raw_value
                )
            )
        ):
            try:
                number = float(raw_value)
            except (TypeError, ValueError, OverflowError):
                pass
            else:
                if math.isfinite(number):
                    return str(number + 0.0)  # -0.0 is 0.0
        return str(raw_value)

    def format_metric_result(
        self,
        metric_info: Mapping[str, Any],
        rows: Iterable[Mapping[str, Any]],
        buckets: Sequence[str],
        units: Mapping[str, str],
    ) -> Row:
        series: dict[str, dict[str, Any]] = {}
        is_annotation = metric_info.get("type") == "annotation_metric"
        for row in rows:
            raw_val = row.get("breakdown_value", "total")
            label = (
                str(raw_val)
                if is_annotation
                else self._format_breakdown_label(raw_val)
            )
            name = label or NOT_SET_LABEL
            bucket = _bucket_key(row.get("time_bucket", ""))
            _place_once(
                series.setdefault(name, {}), bucket, _finite_rounded(row.get("value"))
            )
        ranked, total = rank_and_cap_series(series or {"total": {}})
        name = metric_info.get("name", "")
        unit = units.get(metric_info.get("id") or name, units.get(name, ""))
        points = [
            {"name": label, "data": _filled(values, buckets)}
            for label, values in ranked.items()
        ]
        return self._published(metric_info, points, total, unit)

    @staticmethod
    def _published(
        metric_info: Mapping[str, Any],
        series: list[Row],
        total: int,
        unit: str,
        **extra: Any,
    ) -> Row:
        published = {
            "id": metric_info.get("id", ""),
            "name": metric_info.get("name", ""),
            "aggregation": metric_info.get("aggregation", "avg"),
            "unit": unit,
            "series": series,
            "series_total": total,
            "series_truncated": len(series) < total,
            **extra,
        }
        for name in DASHBOARD_QUERY_METADATA_FIELDS:
            if name in metric_info:
                published[name] = metric_info[name]
        if metric_info.get("error"):
            published["error"] = metric_info["error"]
        return published

    def _envelope(self, metrics: list[Row]) -> Row:
        start, end = self.parse_time_range()
        return {
            "metrics": metrics,
            "time_range": {"start": start.isoformat(), "end": end.isoformat()},
            "granularity": self.granularity,
        }

    def format_results(
        self, metric_results: Iterable[tuple[Mapping[str, Any], list[Row]]]
    ) -> Row:
        buckets = generate_time_buckets(*self.parse_time_range(), self.granularity)
        return self._envelope(
            [
                self.format_metric_result(info, rows, buckets, self.UNITS)
                for info, rows in metric_results
            ]
        )


# -- trace dashboards ----------------------------------------------------------------------

METRIC_UNITS: dict[str, str] = {
    "latency": "ms",
    "error_rate": "%",
    "tokens": "tokens",
    "input_tokens": "tokens",
    "output_tokens": "tokens",
    "prompt_tokens": "tokens",
    "completion_tokens": "tokens",
    "total_tokens": "tokens",
    "agent_talk_percentage": "%",
    "time_to_first_token": "ms",
    "cost": "$",
    **dict.fromkeys(
        (
            "session_count",
            "user_count",
            "trace_count",
            "span_count",
            "model",
            "status",
            "service_name",
            "span_kind",
            "provider",
            "environment",
            "release",
            "session",
            "user",
            "user_id_type",
            "prompt_name",
            "prompt_version",
            "prompt_label",
            "tag",
        ),
        "",
    ),
}

# A numeric metric -> its value on one span, NULL where the span has none.
_TALK = "attributes['call.talk_ratio']"
_TTFT = "attributes['gen_ai.server.time_to_first_token']"
_NUMERIC_COLUMNS = {
    "latency": "duration_ms",
    "error_rate": "if(status = 'ERROR', 1.0, 0.0)",
    "tokens": "total_tokens",
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "prompt_tokens": "input_tokens",
    "completion_tokens": "output_tokens",
    "total_tokens": "total_tokens",
    "cost": "cost_usd",
    # Milliseconds; a span that says it holds seconds is read times 1000.
    "time_to_first_token": (
        f"if(ifNull(attributes['traceai.timing.server_ttft.unit'], '') = 's', "
        f"{_TTFT} * 1000, {_TTFT})"
    ),
    # The agent's share of the talking on the root of a voice call. ``kind`` has
    # no word for a conversation: the server stores CUSTOM there.
    "agent_talk_percentage": (
        "if(parent_span_id IS NULL "
        "AND ifNull(attributes['observation_type'], '') = 'conversation' "
        f"AND ifNull({_TALK} >= 0, false), round({_TALK} / ({_TALK} + 1) * 100, 2), NULL)"
    ),
}
# What a span with one of these has to have: a quick test before the slow value.
_MEASURED = {"time_to_first_token": _TTFT, "agent_talk_percentage": _TALK}
_MEASURED_SQL = frozenset(_NUMERIC_COLUMNS[name] for name in _MEASURED)
# Both values without their tests, over groups of spans that meet them.
_TTFT_FACTOR = "if(ifNull(attributes['traceai.timing.server_ttft.unit'], '') = 's', 1000, 1)"
_TALK_SHARE = f"round({_TALK} / ({_TALK} + 1) * 100, 2)"
# A text dimension -> its value on one span. The added columns are read out of
# ``attributes``, where the server keeps them as well and finds them faster.
_TEXT_COLUMNS = {
    "project": "project_id",
    "trace_count": "trace_id",
    "span_count": "span_id",
    "model": "ifNull(model, '')",
    "status": "ifNull(status, '')",
    "provider": "ifNull(provider, '')",
    "service_name": "ifNull(attributes['service_name'], '')",
    "span_kind": "ifNull(attributes['observation_type'], '')",
    "environment": "ifNull(attributes['environment'], '')",
    "release": "ifNull(attributes['release'], '')",
}
# Dimensions whose label is in another table, joined before aggregation.
_USER_NAMES = frozenset({"user", "user_count", "user_id_type"})
_SESSION_NAMES = frozenset({"session", "session_count"})
_PROMPT_NAMES = frozenset({"prompt_name", "prompt_version", "prompt_label"})
_TEXT_NAMES = (
    frozenset(_TEXT_COLUMNS) | _USER_NAMES | _SESSION_NAMES | _PROMPT_NAMES | {"tag"}
)
SYSTEM_METRICS = frozenset(_NUMERIC_COLUMNS) | _TEXT_NAMES
_NULL_ABSENT_METRICS = frozenset({"agent_talk_percentage", "time_to_first_token"})

PRESENCE_SYSTEM_METRIC_FILTERS = frozenset({"has_eval", "has_annotation"})
SKILL_DIMENSIONS = frozenset({"skill", "skill_version", "skill_agent", "skill_file"})
EVAL_SOURCE_DIMENSIONS = frozenset({"source", "eval_source"})
EVAL_DATASET_DIMENSION = "dataset"
DISTRIBUTION_QUERY_MODE = "distribution"
DISTRIBUTION_BUCKET_COUNT = 10
NOT_SET_LABEL = "(not set)"
_NOT_SET = f"'{NOT_SET_LABEL}'"
_TRACE_SOURCES = ("traces", "", "all", "both", None)

_EVAL_SOURCE_LABELS = (
    ("tracer", "(trace)"),
    ("feedback", "(feedback)"),
    ("tracer_composite", "(composite)"),
    ("dataset_evaluation", "(dataset)"),
    ("experiment", "(experiment)"),
    ("prompt_template", "(prompt)"),
    ("eval_playground", "(playground)"),
    ("eval_playground_test", "(playground)"),
    ("standalone_v2", "(sdk)"),
    ("simulate", "(simulation)"),
    ("simulate_tool_evaluation", "(simulation)"),
    ("voice_call", "(simulation)"),
    ("text_call", "(simulation)"),
    ("fix_your_agent", "(fix-your-agent)"),
    (FIX_CHECK_RUN_EVAL_SOURCE, "(fix-your-agent)"),
    ("trace_error_analysis", "(error-analysis)"),
    ("error_localizer", "(error-analysis)"),
    ("run_prompt_improve", "(prompt-improve)"),
    ("composite_eval", "(composite)"),
    ("composite_eval_adhoc", "(composite)"),
    ("composite_eval_dataset", "(composite)"),
)


def _eval_source_label_sql(exclude: str) -> str:
    """Names where an eval ran when it has no ``exclude`` to be named by."""
    own = {"project": "tracer", "dataset": "dataset_evaluation"}[exclude]
    branches = "".join(
        f"e.source = '{source}', '{label}', "
        for source, label in _EVAL_SOURCE_LABELS
        if source != own
    )
    return f"multiIf({branches}e.source = '', '(unknown)', '(no {exclude})')"


def created_ns_sql(column: str = "created_at") -> str:
    """A mirrored timestamptz, which is stored as text, in epoch nanoseconds."""
    return f"toUnixTimestamp64Nano(parseDateTime64BestEffortOrNull({column}, 6))"


_ROW_LIVE = "NOT ifNull(deleted, false)"
# A row that was deleted in PostgreSQL, and not only marked by the application.
_NO_TOMBSTONE = "_peerdb_is_deleted = 0"
# The pattern inside a SQL literal, where a backslash is written twice.
_NUMERIC_PATTERN_SQL = EVAL_NUMERIC_OUTPUT_PATTERN.replace("\\", "\\\\")


def canonical_number_sql(column: str) -> str:
    """The text of an attribute that holds numbers, the same one for ``10``,
    ``'10'`` and ``'10.0'``, so that they are one group before anything is
    aggregated. What is no finite number keeps its own text, and NULL stays NULL.
    """
    text = f"toString({column})"
    number = f"toFloat64OrNull({text})"
    # Plus 0.0: -0.0 is 0.0.
    return f"if(isFinite({number}), toString({number} + 0.0), {text})"


def eval_pass_sql(score: str, text: str) -> str:
    return f"(ifNull({score}, 0) >= 1.0 OR lower({text}) IN {sql_str_set(EVAL_TRUTHY_OUTPUTS)})"


def _json_labels_sql(arguments: str) -> str:
    """The text items of a JSON list, joined; ``(not set)`` for none."""
    texts = (
        "arrayFilter(x -> x != '', arrayMap(c -> if(JSONType(c) = 'String', "
        "ifNull(JSONExtract(c, 'String'), ''), ''), "
        f"ifNull(JSONExtractArrayRaw({arguments}), [])))"
    )
    return f"if(empty({texts}), {_NOT_SET}, arrayStringConcat({texts}, ', '))"


def eval_choice_label_sql(text: str) -> str:
    """The label of a choice eval: a bare label, a list of them, or an object
    with ``choice`` or ``choices``."""
    choice = f"ifNull(JSONExtractString({text}, 'choice'), '')"
    return (
        f"multiIf(JSONType({text}, 'choice') = 'String' AND {choice} != '', {choice}, "
        f"JSONType({text}, 'choices') = 'Array', "
        + _json_labels_sql(f"{text}, 'choices'")
        + f", JSONType({text}) = 'Array', {_json_labels_sql(text)}, "
        f"JSONHas({text}, 'choice') OR JSONHas({text}, 'choices') OR {text} = '', "
        f"{_NOT_SET}, {text})"
    )


def eval_label_sql(alias: str, output_type: str) -> str:
    """The breakdown label of an eval row of ``alias``."""
    score, text = f"{alias}.score", f"{alias}.output_text"
    if output_type == "PASS_FAIL":
        return f"if({eval_pass_sql(score, text)}, 'Passed', 'Failed')"
    if output_type in ("CHOICE", "CHOICES"):
        return eval_choice_label_sql(text)
    return f"toString(toInt64(round(ifNull({score}, 0) * 100)))"


def _pass_fail_value(value: Any) -> Any:
    """Saved widgets hold 1/0 or true/false where the API now sends labels."""
    if isinstance(value, list):
        return [_pass_fail_value(item) for item in value]
    token = str(value).strip().lower()
    if token in {"passed", "pass", "true", "1", "1.0"}:
        return "Passed"
    if token in {"failed", "fail", "false", "0", "0.0"}:
        return "Failed"
    return value


def annotation_number_sql(column: str) -> str:
    """A rating or a number of a stored annotation, NULL for none."""
    return (
        f"if(JSONHas({column}, 'rating'), JSONExtractFloat({column}, 'rating'), "
        f"JSONExtractFloat({column}, 'value'))"
    )


def annotation_vote_sql(column: str) -> str:
    """``up``, ``down`` or ``''``: wrapped in ``{"value": ...}`` or bare, as text
    or as a boolean."""
    votes = []
    for arguments in (f"{column}, 'value'", column):
        read = f"JSONExtract({column}, 'String')"
        if arguments != column:
            read = f"JSONExtractString({arguments})"
        votes.append(
            f"JSONType({arguments}) = 'Bool', if({read} IN ('true', '1'), 'up', 'down')"
        )
        votes.append(f"JSONType({arguments}) = 'String', ifNull({read}, '')")
    return f"multiIf({', '.join(votes)}, '')"


def annotation_choices_sql(column: str) -> str:
    """The distinct selected labels of a categorical annotation."""
    return (
        "arrayDistinct(arrayFilter(x -> x != '', arrayMap(x -> "
        "ifNull(JSONExtract(x, 'String'), ''), "
        f"ifNull(JSONExtractArrayRaw({column}, 'selected'), []))))"
    )


_THUMB_TOKENS = {
    **dict.fromkeys(("thumbs up", "thumbs_up", "up", "true"), "up"),
    **dict.fromkeys(("thumbs down", "thumbs_down", "down", "false"), "down"),
}


def coarse_start_sql(granularity: str) -> str:
    """The start of the minute, hour or day a span starts in: the finest of them
    that ``granularity`` needs. Spans are grouped by it and by stored columns
    without one of them being kept, 0.1 s for 400,000. Grouped by a division, or
    joined first, they do not fit the memory of a query."""
    name = {"minute": "Minute", "hour": "Hour"}.get(granularity, "Day")
    return f"toStartOf{name}(start_ns)"


def root_ids_sql(scope: str) -> str:
    """``root_trace`` and ``root_span`` of the roots in ``scope``, a predicate
    over ``spans``. Join it with a plain read: any other column of the spans that
    an attribute selects is slow to compute with, 1.2 s for 18,000 roots among
    200,000 spans instead of 0.15 s."""
    return union_sql(
        "trace_id AS root_trace, span_id AS root_span",
        [f"{scope} AND {arm}" for arm in root_arms(scope)],
    )


class _SpanSource:
    """``spans`` narrowed to the columns a statement uses, with its joins.

    ``column(sql)`` names the column ``sql`` as the outer query sees it. While
    there is no join that is ``sql`` itself, so a simple metric stays a plain
    grouped read of ``spans``, which the server answers from column files. With
    a join the relation reads what ``sql`` is made of, and ``sql`` is computed
    outside it.
    """

    _REFERENCE = re.compile(r"\bs\.c(\d+)\b")
    # What a column is made of: an attribute or a stored column. A text and a
    # parameter come first, so that what is written in one is left alone.
    _PART = re.compile(
        r"(?P<attribute>attributes\[(?:'[^']*'|\{\w+:String\})\])"
        r"|'(?:[^'\\]|\\.)*'|\{\w+:[^}]*\}|(?P<name>[A-Za-z_]\w*)(?P<call>\s*\()?"
    )
    _STORED: Final = frozenset(
        "project_id trace_id span_id parent_span_id user_id session_id name kind status "
        "model provider prompt_version start_ns duration_ms cost_usd total_tokens "
        "input_tokens output_tokens tags".split()
    )
    _WORDS: Final = frozenset("AND OR NOT IS IN NULL AS true false".split())

    def __init__(self, where: list[str], *, roots: bool = False) -> None:
        self.where = where
        self.roots = roots  # only the roots of their traces
        # For an aggregate that counts a value once however often it is there:
        # ``coarse_start_sql``. Equal rows are then made one before any join.
        self.distinct_by: str | None = None
        # A stored number of which only the sum is asked: summed along with that.
        self.summed: str | None = None
        # How many spans (or values) such a row stands for, as ``s.weight``.
        self.weight: str | None = None
        # A test of ``tags`` in ``outer`` -> the same over ``TAGS_MARK``, which is
        # quick to read and which older spans lack.
        self.tag_tests: dict[str, str] = {}
        # What every span of ``where`` meets; later tests are appended to it.
        self._scope = " AND ".join(where)
        self.outer: list[str] = []
        self.joins: list[str] = []
        self._columns: dict[str, int] = {}
        self._joined: set[str] = set()

    def column(self, sql: str) -> str:
        return f"s.c{self._columns.setdefault(sql, len(self._columns))}"

    def sql_of(self, column: str) -> str | None:
        """What ``column`` gave a name to."""
        named = {f"s.c{number}": sql for sql, number in self._columns.items()}
        return named.get(column)

    def join(self, key: str, sql: str) -> None:
        if key not in self._joined:
            self._joined.add(key)
            self.joins.append(sql)

    def inline(self, text: str) -> str:
        """``text`` over ``spans`` itself."""
        by_index = {index: sql for sql, index in self._columns.items()}
        return self._REFERENCE.sub(lambda m: f"({by_index[int(m[1])]})", text)

    def over_stored(self, text: str, named: Callable[[str], str | None]) -> str | None:
        """``text`` over what ``named`` calls the stored columns and attributes it
        is made of; ``None`` as soon as that has no name for one."""
        refused = False

        def part(match: re.Match[str]) -> str:
            nonlocal refused
            stored = match["attribute"]
            if match["name"] and not match["call"] and match["name"] not in self._WORDS:
                stored = match["name"]
            if not stored:
                return match[0]
            name = named(stored)
            refused = refused or name is None
            return name or ""

        made = self._PART.sub(part, self.inline(text))
        return None if refused else made

    def render(self, *selected: str) -> tuple[list[str], str]:
        """``selected`` with their columns resolved, and the FROM and WHERE."""
        joined = list(self.joins)
        if self.roots:
            joined.insert(
                0,
                f"SEMI LEFT JOIN ({root_ids_sql(self._scope)}) AS roots "
                f"ON roots.root_span = {self.column('span_id')} "
                f"AND roots.root_trace = {self.column('trace_id')}",
            )
        by_index = {index: sql for sql, index in self._columns.items()}
        if joined:
            read: dict[str, int] = {}

            def part(match: re.Match[str]) -> str:
                stored = match["attribute"]
                if match["name"] and not match["call"] and match["name"] not in self._WORDS:
                    stored = match["name"]
                    if stored not in self._STORED:
                        # The server would answer NULL for it, without an error.
                        raise ValueError(f"unknown span column: {stored}")
                return f"s.r{read.setdefault(stored, len(read))}" if stored else match[0]

            made = {i: self._PART.sub(part, sql) for i, sql in by_index.items()}

            def outside(text: str) -> str:
                return self._REFERENCE.sub(lambda m: f"({made[int(m[1])]})", text)

            def key(text: str) -> str:
                """A join key stays a plain column: NULL meets nothing, and
                nothing that is joined has the empty text for a key."""
                return self._REFERENCE.sub(
                    lambda m: re.sub(r"^ifNull\((s\.r\d+), ''\)$", r"\1", made[int(m[1])]),
                    text,
                )

            joins = "\n".join(map(key, joined))
            chosen, outer = list(map(outside, selected)), list(map(outside, self.outer))
            once = ""
            if self.distinct_by and read:
                read = {
                    self.distinct_by if sql == "start_ns" else sql: i
                    for sql, i in read.items()
                }
                keys = [f"r{i}" for sql, i in read.items() if sql != self.summed]
                once = f" GROUP BY {', '.join(keys)}" if keys else ""
                if self.summed in read:
                    read[f"sum({self.summed})"] = read.pop(self.summed)
            columns = ", ".join(f"{sql} AS r{i}" for sql, i in read.items())
            if self.weight and once:
                columns += f", {self.weight} AS weight"
            source = (
                f"FROM (SELECT {columns or 'span_id AS r0'} FROM spans "
                f"WHERE {' AND '.join(self.where)}{once}) AS s\n{joins}"
            )
            if outer:
                source += f"\nWHERE {' AND '.join(outer)}"
            return chosen, source

        predicates = [*self.where, *map(self.inline, self.outer)]
        return (
            [*map(self.inline, selected)],
            f"FROM spans WHERE {' AND '.join(predicates)}",
        )


class _Relation:
    """A derived relation with its joins and conditions, for a statement whose
    rows are not spans."""

    def __init__(self, relation: str) -> None:
        self.relation = relation
        self.outer: list[str] = []
        self.joins: list[str] = []
        self._joined: set[str] = set()

    def join(self, key: str, sql: str) -> None:
        if key not in self._joined:
            self._joined.add(key)
            self.joins.append(sql)

    def render(self, *selected: str) -> tuple[list[str], str]:
        body = "\n".join([f"FROM {self.relation}", *self.joins])
        if self.outer:
            body += f"\nWHERE {' AND '.join(self.outer)}"
        return list(selected), body


class _EvalRoots:
    """The root span of each evaluated trace, joined to the eval rows as ``r``.

    Collects what the breakdowns and filters need of it, so a metric that needs
    nothing of a span reads none. A trace with several roots counts by its
    first; with span filters, by its first that passes them.
    """

    def __init__(
        self, builder: DashboardQueryBuilder, source: _Relation, bind: Bind
    ) -> None:
        self.spans = _SpanSource(builder._scope(bind), roots=True)
        self.filters: list[Mapping[str, Any]] = []
        # Other evals joined for this metric: template id -> alias.
        self.companions: dict[str, str] = {}
        self._builder, self._source, self._bind = builder, source, bind
        self._columns: dict[str, int] = {}

    def column(self, sql: str) -> str:
        return f"r.d{self._columns.setdefault(sql, len(self._columns))}"

    def attach(self) -> None:
        if not self._columns and not self.filters:
            return
        self._builder._apply_span_filters(self.spans, self.filters, self._bind)
        wanted = [
            self.spans.column(name)
            for name in ("project_id", "trace_id", "start_ns", "span_id")
        ]
        selected, body = self.spans.render(*wanted, *self._columns)
        names = [
            "p",
            "t",
            "started",
            "span",
            *(f"d{i}" for i in range(len(self._columns))),
        ]
        columns = ", ".join(
            f"{sql} AS {name}" for sql, name in zip(selected, names, strict=True)
        )
        self._source.join(
            "roots",
            "LEFT JOIN (SELECT *, 1 AS matched FROM (SELECT *, row_number() OVER "
            "(PARTITION BY p, t ORDER BY started, span) AS place "
            f"FROM (SELECT {columns} {body}) AS every_root) AS placed WHERE place = 1) "
            "AS r ON r.t = e.t AND r.p = e.p",
        )
        if self.filters:
            self._source.outer.append("ifNull(r.matched, 0) = 1")


class DashboardQueryBuilder(WidgetQueryBuilder):
    """A widget over traces: spans, and the evals and annotations on them."""

    UNITS = METRIC_UNITS
    # Adds one whole-window row per series (``is_period_aggregate = 1``), which
    # ``format_results`` publishes as the series' ``aggregate_value``.
    include_period_aggregate = False
    # Above this sample count, dashboard quantiles switch from ``quantileExact``
    # (8 B/sample, spills at 32 MiB) to ``quantile`` (O(1) ~4 KiB DdSketch).
    _EXACT_QUANTILE_ROW_LIMIT: int = 500_000

    def __init__(self, query_config: Mapping[str, Any]) -> None:
        super().__init__(query_config)
        self.project_ids = [str(item) for item in query_config.get("project_ids") or ()]
        self.group_by = query_config.get("group_by")
        labels = query_config.get("annotation_label_ids_by_project")
        self.annotation_label_ids_by_project = (
            {
                str(project): list(dict.fromkeys(str(label) for label in ids))
                for project, ids in labels.items()
            }
            if isinstance(labels, Mapping)
            else None
        )
        self._stored_aggregations: dict[tuple[str, str], str] = {}

    def metric_info(self, metric: Mapping[str, Any]) -> Row:
        info = super().metric_info(metric)
        key = (
            str(metric.get("label_id") or metric.get("name", "")),
            info["aggregation"],
        )
        info["aggregation"] = self._stored_aggregations.get(key, info["aggregation"])
        return info

    # -- presence filters, also asked by the view -----------------------------------------

    @staticmethod
    def _filter_name(item: Mapping[str, Any]) -> str:
        return str(
            item.get("metric_name") or item.get("name") or item.get("id") or ""
        ).lower()

    @staticmethod
    def _filter_type(item: Mapping[str, Any]) -> str:
        return str(item.get("metric_type") or item.get("type") or "")

    @classmethod
    def _presence_name(cls, item: Mapping[str, Any]) -> str:
        if cls._filter_type(item) != "system_metric":
            return ""
        name = cls._filter_name(item)
        return name if name in PRESENCE_SYSTEM_METRIC_FILTERS else ""

    @staticmethod
    def _presence_constant(item: Mapping[str, Any]) -> bool | None:
        """``has_eval`` is known for every row, so is-set is always true and
        is-not-set never. None for a comparison with true or false."""
        operator = item.get("operator")
        if operator in ("is_set", "is_not_null"):
            return True
        return False if operator in ("is_not_set", "is_null") else None

    @classmethod
    def filter_requires_annotation_labels(
        cls, item: Mapping[str, Any], *, trace_only: bool
    ) -> bool:
        return (
            cls._presence_name(item) == "has_annotation"
            and item.get("source", "traces") in _TRACE_SOURCES
            and (trace_only or cls._presence_constant(item) is None)
        )

    @classmethod
    def filter_is_other_source_annotation_presence(
        cls, item: Mapping[str, Any]
    ) -> bool:
        """A ``has_annotation`` filter of another source; a trace read skips it."""
        return (
            cls._presence_name(item) == "has_annotation"
            and item.get("source", "traces") not in _TRACE_SOURCES
        )

    # -- one metric ------------------------------------------------------------------------

    def build_metric_query(self, metric: Mapping[str, Any]) -> Statement:
        if not self.project_ids:
            raise ValueError("a trace dashboard needs its projects")
        metric_type = metric.get("type", "system_metric")
        filters = [*metric.get("filters", []), *self.global_filters]
        self._refuse_skills(filters)
        bind = Bind()
        if metric_type == "eval_metric":
            return self._eval_metric(metric, filters, bind)
        if metric_type == "annotation_metric":
            return self._annotation_metric(metric, filters, bind)
        if metric_type not in ("system_metric", "custom_attribute"):
            raise ValueError(f"Unknown metric type: {metric_type}")
        return self._span_metric(metric, filters, bind)

    def _refuse_skills(self, filters: Iterable[Mapping[str, Any]]) -> None:
        """Skill cohorts and skill filters have no TrajectDB statement yet. They
        are refused: leaving the filter out would show unfiltered numbers."""
        grouped = any(
            item.get("type", "system_metric") == "system_metric"
            and item.get("name") in SKILL_DIMENSIONS
            for item in self.breakdowns
        )
        filtered = any(
            ((item.get("canonical_filter") or item).get("filter_config") or {}).get(
                "col_type"
            )
            == "SKILL"
            for item in filters
        )
        if grouped or filtered:
            raise InvalidMetricCombinationError(
                "Skill breakdowns and skill filters are not available on dashboards yet."
            )

    def _window(self, bind: Bind) -> tuple[datetime, datetime]:
        start, end = self.parse_time_range()
        bind.named("start_ns", to_ns(start), "Int64")
        bind.named("end_ns", to_ns(end), "Int64")
        return start, end

    def _projects(self, bind: Bind) -> str:
        return bind.named("project_ids", self.project_ids, "Array(String)")

    def _scope(self, bind: Bind) -> list[str]:
        return [f"project_id IN {self._projects(bind)}", "is_deleted = 0"]

    def _span_metric(
        self, metric: Mapping[str, Any], filters: list[Row], bind: Bind
    ) -> Statement:
        start, end = self._window(bind)
        source = _SpanSource(
            [
                *self._scope(bind),
                "start_ns >= {start_ns:Int64}",
                "start_ns < {end_ns:Int64}",
            ]
        )
        value, aggregation, rate = self._span_value(metric, source, bind)
        self._apply_span_filters(source, filters, bind)
        labels = self._span_breakdowns(source, bind)
        if not self.group_by and (
            grouped := self._grouped(source, labels, value, aggregation, rate)
        ):
            return self._ordered(grouped, bool(labels), bind)
        bucket = bucket_sql(self.granularity, source.column("start_ns"), start, end)
        if self.group_by:
            return self._top_values(
                source, bucket, labels, value, aggregation, rate, bind
            )
        aggregate = self._sum_first(source, value, aggregation, [bucket, *labels])
        if rate:
            aggregate = rescale_rate_to_percent(aggregate, aggregation)
        return self._bucketed(
            source, bucket, self._joined_label(labels), aggregate, bind
        )

    # -- a metric in one pass over column files ----------------------------------------------
    #
    # ``SELECT toStartOfDay(start_ns), <stored columns>, sum(...) FROM spans GROUP BY``
    # takes 3 ms for 250,000 spans over 90 days. With anything computed in it, a
    # bucket made by a division, a label with ``ifNull``, ``if(status = 'ERROR', 1, 0)``
    # or a join on the roots, the same chart takes 0.6 to 14 s. So the spans are
    # grouped by what is stored, and the rest is computed from those groups.

    _BUCKETS: Final = {
        "minute": "toStartOfMinute(start_ns)",
        "hour": "toStartOfHour(start_ns)",
        "day": "toStartOfDay(start_ns)",
        "week": "toMonday(start_ns)",
        "month": "toStartOfMonth(start_ns)",
        "year": "toStartOfYear(start_ns)",
    }
    # What a group can be made of besides attributes: columns with few values.
    _KEYS: Final = frozenset({"project_id", "model", "status", "provider"})
    _SUMMED: Final = frozenset(
        {"duration_ms", "cost_usd", "total_tokens", "input_tokens", "output_tokens"}
    )
    # An aggregation of values from the groups' ``n`` values, their ``total``, how
    # many are there (``held``), the lowest and the highest, each times ``{by}``.
    _MERGED: Final = {
        "avg": "sum(total{by}) / nullIf(sum(held), 0)",
        "sum": "sum(total{by})",
        "count": "ifNull(sum(n), 0)",
        "min": "min(low{by})",
        "max": "max(high{by})",
    }

    def _ordered(self, rows: str, labelled: bool, bind: Bind) -> Statement:
        names = "time_bucket, breakdown_value" if labelled else "time_bucket"
        limit = bind.named("result_rows", self.max_result_rows() + 1, "UInt64")
        return f"{rows}\nORDER BY {names}\nLIMIT {limit}", bind.params

    def _grouped(
        self,
        source: _SpanSource,
        labels: Sequence[str],
        value: str,
        aggregation: str,
        rate: bool,
    ) -> str | None:
        """The metric's rows without their order, ``None`` when it needs a join or
        cannot be told from groups of spans."""
        counted = value.startswith("nullIf(")
        stored = source.sql_of(value.removeprefix("nullIf(").removesuffix(", '')"))
        if source.joins or stored is None or any("arrayJoin" in x for x in labels):
            return None
        keys: dict[str, str] = {}

        def key(part: str) -> str | None:
            if part not in self._KEYS and not part.startswith("attributes["):
                return None
            return keys.setdefault(part, f"k{len(keys)}")

        label = self._joined_label(labels)
        shown = source.over_stored(label, key) if label else ""
        if shown is None:
            return None
        inside, outside = list(source.where), []
        for test in source.outer:
            if stored in _MEASURED_SQL and test == f"{value} IS NOT NULL":
                continue  # what is left of it is in ``inside``
            if test in source.tag_tests:
                continue  # an arm of its own below
            over = source.over_stored(test, key)
            if over is None:
                inside.append(source.inline(test))
            else:
                outside.append(over)
        facts, merged, roots = {"n": "count()"}, None, source.roots
        if counted:
            if stored == "span_id":
                merged = self._MERGED["count"]
            elif stored != "trace_id" and (over := source.over_stored(value, key)):
                merged = f"uniqExact({over})"
        elif aggregation in self._MERGED:
            if stored == _NUMERIC_COLUMNS["agent_talk_percentage"]:
                # No sum of the ratios gives that of the shares: a ratio is a group.
                inside += [f"{_TALK} >= 0", "attributes['observation_type'] = 'conversation'"]
                roots = True
                share = source.over_stored(_TALK_SHARE, key)
                merged = {
                    "avg": f"sum({share} * n) / nullIf(sum(n), 0)",
                    "sum": f"sum({share} * n)",
                    "count": self._MERGED["count"],
                    "min": f"min({share})",
                    "max": f"max({share})",
                }[aggregation]
            elif stored == _NUMERIC_COLUMNS["error_rate"]:
                if aggregation in ("min", "max"):
                    return None
                facts = {
                    "avg": {"total": "countIf(status = 'ERROR')", "held": "count()"},
                    "sum": {"total": "countIf(status = 'ERROR')"},
                    "count": {"n": "count()"},
                }[aggregation]
                # Times 1.0: the sum of a 0/1 rate is no whole number to its reader.
                merged = self._MERGED[aggregation].format(by=" * 1.0")
            elif stored in self._SUMMED or stored in _MEASURED_SQL:
                timed = stored in _MEASURED_SQL
                number = _TTFT if timed else stored
                by = f" * {source.over_stored(_TTFT_FACTOR, key)}" if timed else ""
                facts = {
                    "avg": {"total": f"sum({number})", "held": f"count({number})"},
                    "sum": {"total": f"sum({number})"},
                    "count": {"n": "count()"},
                    "min": {"low": f"min({number})"},
                    "max": {"high": f"max({number})"},
                }[aggregation]
                merged = self._MERGED[aggregation].format(by=by)
                if aggregation == "sum" and stored.endswith("_tokens"):
                    merged = f"toInt64({merged})"  # a sum of sums is a float
            if merged and rate:
                merged = rescale_rate_to_percent(merged, aggregation)
        scope = " AND ".join(source.where)
        if merged is not None:
            arms = root_arms(scope) if roots else [""]
            if tagged := source.tag_tests:
                slow = " AND ".join(map(source.inline, tagged))
                tag_arms = [
                    " AND ".join([f"{TAGS_MARK_SQL} IS NOT NULL", *tagged.values()]),
                    f"{unmarked_sql(TAGS_MARK_SQL, scope)} AND {slow}",
                ]
                arms = [" AND ".join(filter(None, both)) for both in product(arms, tag_arms)]
            return self._from_groups(facts, merged, keys, shown, inside, outside, arms)
        # A quantile, or how many traces: those of two groups do not add up.
        plain = stored in self._SUMMED or stored.startswith("attributes[")
        if outside or source.tag_tests or not (plain or counted):
            return None
        aggregate = f"uniqExact({stored})" if counted else aggregate_sql(aggregation, stored)
        approx_template = None if counted else _APPROX_QUANTILES.get(aggregation)
        approx_aggregate = approx_template.format(col=stored) if approx_template else None
        if source.roots:
            return self._of_roots(
                aggregate,
                stored,
                counted,
                aggregation,
                keys,
                shown,
                inside,
                approx_aggregate,
            )
        return self._from_spans(aggregate, keys, shown, inside, approx_aggregate)

    def _from_groups(
        self,
        facts: Mapping[str, str],
        merged: str,
        keys: Mapping[str, str],
        label: str,
        inside: Sequence[str],
        outside: Sequence[str],
        arms: Sequence[str],
    ) -> str:
        made = [f"{sql} AS {name}" for sql, name in keys.items()]
        made += [f"{sql} AS {name}" for name, sql in facts.items()]
        groups = " UNION ALL ".join(
            f"SELECT {self._BUCKETS.get(self.granularity, self._BUCKETS['day'])} AS b, "
            f"{', '.join(made)} FROM spans WHERE "
            f"{' AND '.join([*inside, arm] if arm else inside)} "
            f"GROUP BY {', '.join(['b', *keys.values()])}"
            for arm in arms
        )
        tests = f" WHERE {' AND '.join(f'({test})' for test in outside)}" if outside else ""
        body = f"FROM ({groups}) AS spans_by_column{tests}"
        shown = f", {label} AS breakdown_value" if label else ""

        def rows(bucket: str, period: int, names: Sequence[str]) -> str:
            flag = f", {period} AS is_period_aggregate" if self.include_period_aggregate else ""
            by = f"\nGROUP BY {', '.join(names)}" if names else ""
            return f"SELECT {bucket} AS time_bucket{shown}, {merged} AS value{flag}\n{body}{by}"

        labelled = ["breakdown_value"] if label else []
        every = rows("b", 0, ["time_bucket", *labelled])
        if self.include_period_aggregate:
            every = f"SELECT * FROM (\n{every}\nUNION ALL\n{rows('0', 1, labelled)}\n) AS both_rows"
        return every

    def _of_roots(
        self,
        aggregate: str,
        stored: str,
        counted: bool,
        aggregation: str,
        keys: Mapping[str, str],
        shown: str | None,
        inside: Sequence[str],
        approx_aggregate: str | None = None,
    ) -> str | None:
        """A quantile (or distinct count) of the roots.

        When every span in scope carries ``ROOT_MARK_SQL`` (the production
        fast path), a pure single-table vectorized scan (no ``OR``, no
        ``span_id IN (...)``) runs on Path 4.7, switching from
        ``quantileExact`` to streaming ``quantile`` (DdSketch) above
        ``_EXACT_QUANTILE_ROW_LIMIT``. When legacy unmarked spans are present,
        a mathematically disjoint two-branch ``UNION ALL`` reads marked and
        unmarked roots without touching non-root spans.
        """
        reads = [("", "")]
        column = ""
        if shown:
            if len(keys) != 1:
                return None
            ((column, name),) = keys.items()
            if shown != f"(ifNull({name}, ''))":
                return None
            reads = [
                (column, f"{column} != ''"),
                ("", f"({column} IS NULL OR {column} = '')"),
            ]
        inside_sql = " AND ".join(inside)
        bucket = self._BUCKETS.get(self.granularity, self._BUCKETS["day"])
        limit = int(self._EXACT_QUANTILE_ROW_LIMIT)
        ctes = (
            "WITH root_gate AS ("
            f"SELECT countIf({ROOT_MARK_SQL} IS NULL) AS unmarked_cnt, "
            f"countIf({ROOT_MARK_SQL} = '1') AS marked_roots "
            f"FROM spans WHERE {inside_sql})"
        )

        # Pure marked vectorized arms (no OR, no span_id IN).
        marked_arms: list[tuple[str, str]]
        if approx_aggregate is not None:
            marked_arms = [
                (
                    aggregate,
                    f"(SELECT unmarked_cnt FROM root_gate) = 0 "
                    f"AND (SELECT marked_roots FROM root_gate) <= {limit}",
                ),
                (
                    approx_aggregate,
                    f"(SELECT unmarked_cnt FROM root_gate) = 0 "
                    f"AND (SELECT marked_roots FROM root_gate) > {limit}",
                ),
            ]
        else:
            marked_arms = [(aggregate, "(SELECT unmarked_cnt FROM root_gate) = 0")]

        rows: list[str] = []
        for agg_sql, gate_cond in marked_arms:
            for text, test in reads:
                predicates = [*inside, f"{ROOT_MARK_SQL} = '1'", gate_cond]
                if test:
                    predicates.append(test)
                where = " AND ".join(predicates)
                for period in (0, 1) if self.include_period_aggregate else (0,):
                    read = {
                        "time_bucket": "" if period else bucket,
                        "breakdown_value": text,
                    }
                    names = [name for name, sql in read.items() if sql]
                    made = "".join(f"{read[name]} AS {name}, " for name in names)
                    by = f" GROUP BY {', '.join(names)}" if names else ""
                    some = " HAVING count() > 0" if shown and not names else ""
                    gate = f" WHERE {gate_cond}" if not names else ""
                    rows.append(
                        f"SELECT {'0 AS ' if period else ''}time_bucket"
                        + (
                            (", " if text else ", '' AS ") + "breakdown_value"
                            if shown
                            else ""
                        )
                        + ", value"
                        + (
                            f", {period} AS is_period_aggregate"
                            if self.include_period_aggregate
                            else ""
                        )
                        + f" FROM (SELECT {made}{agg_sql} AS value "
                        f"FROM spans WHERE {where}{by}{some}) AS fast_{len(rows)}{gate}"
                    )

        # Mixed legacy arm: marked roots UNION ALL unmarked roots (disjoint!).
        start, end = self.parse_time_range()
        mixed_bucket = bucket_sql(self.granularity, "start_ns", start, end)
        col_sel = f", {column} AS __k" if shown else ""
        mixed_exact_agg = (
            "uniqExact(nullIf(__v, ''))"
            if counted
            else aggregate_sql(aggregation, "__v")
        )
        mixed_arms: list[tuple[str, str]]
        if approx_aggregate is not None:
            mixed_approx_agg = _APPROX_QUANTILES[aggregation].format(col="__v")
            mixed_arms = [
                (
                    mixed_exact_agg,
                    f"(SELECT unmarked_cnt FROM root_gate) > 0 "
                    f"AND (SELECT marked_roots + unmarked_cnt FROM root_gate) <= {limit}",
                ),
                (
                    mixed_approx_agg,
                    f"(SELECT unmarked_cnt FROM root_gate) > 0 "
                    f"AND (SELECT marked_roots + unmarked_cnt FROM root_gate) > {limit}",
                ),
            ]
        else:
            mixed_arms = [
                (mixed_exact_agg, "(SELECT unmarked_cnt FROM root_gate) > 0")
            ]

        for agg_sql, gate_cond in mixed_arms:
            mixed_src = (
                f"(SELECT start_ns, {stored} AS __v{col_sel} FROM spans "
                f"WHERE {inside_sql} AND {ROOT_MARK_SQL} = '1' AND {gate_cond} "
                f"UNION ALL "
                f"SELECT start_ns, {stored} AS __v{col_sel} FROM spans "
                f"WHERE {inside_sql} AND {ROOT_MARK_SQL} IS NULL "
                f"AND parent_span_id IS NULL AND {gate_cond}) AS mixed_{len(rows)}"
            )
            for period in (0, 1) if self.include_period_aggregate else (0,):
                if period:
                    if shown:
                        rows.append(
                            "SELECT 0 AS time_bucket, ifNull(__k, '') AS breakdown_value, "
                            f"{agg_sql} AS value, 1 AS is_period_aggregate "
                            f"FROM {mixed_src} GROUP BY breakdown_value"
                        )
                    else:
                        rows.append(
                            "SELECT 0 AS time_bucket, value, 1 AS is_period_aggregate "
                            f"FROM (SELECT {agg_sql} AS value FROM {mixed_src}) "
                            f"AS mixed_whole_{len(rows)} WHERE {gate_cond}"
                        )
                else:
                    show = ", ifNull(__k, '') AS breakdown_value" if shown else ""
                    group = "time_bucket, breakdown_value" if shown else "time_bucket"
                    flag = (
                        ", 0 AS is_period_aggregate"
                        if self.include_period_aggregate
                        else ""
                    )
                    rows.append(
                        f"SELECT {mixed_bucket} AS time_bucket{show}, "
                        f"{agg_sql} AS value{flag} FROM {mixed_src} GROUP BY {group}"
                    )

        return f"{ctes} SELECT * FROM ({' UNION ALL '.join(rows)}) AS of_roots"

    def _from_spans(
        self,
        aggregate: str,
        keys: Mapping[str, str],
        shown: str | None,
        inside: Sequence[str],
        approx_aggregate: str | None = None,
    ) -> str | None:
        """``aggregate`` over the spans of each bucket and label themselves. A
        label is one stored text, whose NULL and '' are one label: two reads."""
        reads = [("", "")]
        if shown:
            if len(keys) != 1:
                return None
            ((column, name),) = keys.items()
            if shown != f"(ifNull({name}, ''))":
                return None
            reads = [(column, f"{column} != ''"), ("", f"({column} IS NULL OR {column} = '')")]
        bucket = self._BUCKETS.get(self.granularity, self._BUCKETS["day"])
        ctes = ""
        if approx_aggregate is not None:
            limit = int(self._EXACT_QUANTILE_ROW_LIMIT)
            ctes = (
                f"WITH span_gate AS (SELECT count() AS span_cnt FROM spans "
                f"WHERE {' AND '.join(inside)}) "
            )
            agg_arms: list[tuple[str, str]] = [
                (aggregate, f"(SELECT span_cnt FROM span_gate) <= {limit}"),
                (approx_aggregate, f"(SELECT span_cnt FROM span_gate) > {limit}"),
            ]
        else:
            agg_arms = [(aggregate, "")]
        rows = []
        for agg_sql, gate_cond in agg_arms:
            for text, test in reads:
                predicates = [*inside]
                if gate_cond:
                    predicates.append(gate_cond)
                if test:
                    predicates.append(test)
                where = " AND ".join(predicates)
                for period in (0, 1) if self.include_period_aggregate else (0,):
                    # A constant next to ``FROM spans`` reads every span whole, so what
                    # is one is said outside.
                    read = {"time_bucket": "" if period else bucket, "breakdown_value": text}
                    names = [name for name, sql in read.items() if sql]
                    made = "".join(f"{read[name]} AS {name}, " for name in names)
                    by = f" GROUP BY {', '.join(names)}" if names else ""
                    # Without a group there is a row also when there are no spans.
                    some = " HAVING count() > 0" if shown and not names else ""
                    gate = f" WHERE {gate_cond}" if gate_cond and not names else ""
                    rows.append(
                        f"SELECT {'0 AS ' if period else ''}time_bucket"
                        + ((", " if text else ", '' AS ") + "breakdown_value" if shown else "")
                        + ", value"
                        + (f", {period} AS is_period_aggregate" if self.include_period_aggregate else "")
                        + f" FROM (SELECT {made}{agg_sql} AS value "
                        f"FROM spans WHERE {where}{by}{some}) AS read_{len(rows)}{gate}"
                    )
        return f"{ctes}SELECT * FROM ({' UNION ALL '.join(rows)}) AS every_row"

    def _sum_first(
        self, source: _SpanSource, value: str, aggregation: str, others: list[str]
    ) -> str:
        """The aggregate of ``value``. Has the spans grouped before they are joined,
        where it comes out the same: a count of distinct values, a sum or an average
        of a stored number that nothing else asks for, and a share of failures."""
        plain = aggregate_sql(aggregation, value)
        if aggregation == "count_distinct":
            source.distinct_by = coarse_start_sql(self.granularity)
            return plain
        numbers = ("cost_usd", "total_tokens", "input_tokens", "output_tokens")
        stored = source.sql_of(value)
        if aggregation not in ("sum", "avg") or not source.joins or source.roots:
            return plain
        if stored == _NUMERIC_COLUMNS["error_rate"]:
            source.distinct_by = coarse_start_sql(self.granularity)
            source.weight = "count()"
            total = f"sum({value} * s.weight)"
        elif stored in numbers and not any(
            value in text for text in [*others, *source.outer]
        ):
            source.distinct_by = coarse_start_sql(self.granularity)
            source.summed = stored
            if aggregation == "avg":
                source.weight = f"count({stored})"
            total = f"sum({value})"
        else:
            return plain
        return f"{total} / nullIf(sum(s.weight), 0)" if aggregation == "avg" else total

    def _span_value(
        self, metric: Mapping[str, Any], source: _SpanSource, bind: Bind
    ) -> tuple[str, str, bool]:
        """The metric's value on a span, its aggregation, and whether it is a
        0/1 rate. Narrows ``source`` to the spans that count."""
        aggregation = metric.get("aggregation", "avg")
        name = str(metric.get("id") or metric.get("name") or "").lower()
        if metric.get("type", "system_metric") == "custom_attribute":
            return self._attribute_value(
                metric.get("attribute_key", ""),
                metric.get("attribute_type", "number"),
                aggregation,
                source,
                bind,
            )
        if name not in SYSTEM_METRICS:
            if metric.get("property_id"):
                raise InvalidMetricCombinationError(
                    f"Unsupported cataloged system metric: {name}"
                )
            # Old widgets saved a span attribute as a system metric.
            return self._attribute_value(name, "number", aggregation, source, bind)
        if name in _TEXT_NAMES:
            # An identifier or a label is counted, whatever was asked.
            label = self._text_dimension(name, source, bind)
            return f"nullIf({label}, '')", "count_distinct", False
        if name == "latency":
            source.roots = True
        value = source.column(_NUMERIC_COLUMNS[name])
        if name in _NULL_ABSENT_METRICS:
            source.where.append(f"{_MEASURED[name]} IS NOT NULL")
            source.outer.append(f"{value} IS NOT NULL")
        return value, aggregation, name == "error_rate"

    @staticmethod
    def _attribute_value(
        key: Any, kind: str, aggregation: str, source: _SpanSource, bind: Bind
    ) -> tuple[str, str, bool]:
        key = validate_attribute_key(key)
        if kind not in ("number", "string", "text", "boolean"):
            raise InvalidMetricCombinationError(
                "Structured array/map attributes can be filtered, but cannot be "
                "used as dashboard metric values."
            )
        if kind != "number" and aggregation in DASHBOARD_NUMERIC_ONLY_AGGREGATIONS:
            noun = "boolean" if kind == "boolean" else "text"
            raise InvalidMetricCombinationError(
                f"'{aggregation}' can't be applied to the {noun} attribute "
                f"'{key}'. Use count or count distinct, or pick a numeric attribute."
            )
        held = f"attributes[{bind.text(key)}]"
        # A span without the attribute is no observation of it.
        source.where.append(f"{held} IS NOT NULL")
        return source.column(held), aggregation, False

    # -- dimensions ------------------------------------------------------------------------

    def _survivor_map(self, table: str, bind: Bind) -> str:
        return survivor_map_sql(table, f"project_id IN {self._projects(bind)}")

    def _surviving_id(
        self, source: _SpanSource, column: str, table: str, bind: Bind
    ) -> str:
        """The id that ``column`` of a span stands under after a migration merged
        users (sessions): the one that the lists and the value pickers show."""
        held = source.column(f"ifNull({column}, '')")
        alias = f"{column}s"
        source.join(
            alias,
            f"LEFT JOIN {self._survivor_map(table, bind)} AS {alias} "
            f"ON {alias}.any_id = {held}",
        )
        return f"if(ifNull({alias}.survivor, '') = '', {held}, {alias}.survivor)"

    def _one_of(self, survivor: str, table: str, values: Any, bind: Bind) -> str:
        """Whether ``survivor`` is one of these, each named by any of its ids."""
        values = values if isinstance(values, (list, tuple)) else [values]
        asked = bind.texts([stored_id(value) for value in values])
        return (
            f"{survivor} IN (SELECT ifNull(ids.survivor, asked.id) "
            f"FROM (SELECT arrayJoin({asked}) AS id) AS asked "
            f"LEFT JOIN {self._survivor_map(table, bind)} AS ids "
            "ON ids.any_id = asked.id)"
        )

    def _join_users(self, source: _SpanSource, bind: Bind) -> None:
        """Joins the name of the span's end user as ``u``. A merged user has one
        name, whichever of its ids the span or the stored user has."""
        projects = self._projects(bind)
        user = source.column("ifNull(user_id, '')")
        single = len(self.project_ids) == 1
        project = "" if single else source.column("project_id")
        ids = self._survivor_map(USER_REMAP, bind)
        has_remaps = (
            f"(SELECT count() FROM {USER_REMAP} "
            f"WHERE project_id IN {projects} OR project_id = '')"
        )
        p_col = "" if single else "project_id AS p, "
        p_out = "" if single else "named.p AS p, "
        p_live = "" if single else "live.p AS p, "
        p_group = "k" if single else "p, k"
        p_join = "" if single else f" AND u.p = {project}"
        source.join(
            "users",
            f"LEFT JOIN ("
            f"SELECT {p_col}end_user_id AS k, max(user_id) AS label, "
            f"max(user_id_type) AS kind FROM curated_end_users "
            f"WHERE project_id IN {projects} AND {has_remaps} = 0 "
            f"GROUP BY {p_group} "
            f"UNION ALL "
            f"SELECT {p_out}ifNull(every.any_id, named.k) AS k, "
            "named.label AS label, named.kind AS kind FROM ("
            f"SELECT {p_live}ifNull(ids.survivor, live.k) AS k, "
            "max(live.label) AS label, max(live.kind) AS kind FROM ("
            f"SELECT {p_col}end_user_id AS k, user_id AS label, "
            "user_id_type AS kind "
            f"FROM curated_end_users WHERE project_id IN {projects} "
            f"AND {has_remaps} > 0) AS live "
            f"LEFT JOIN {ids} AS ids ON ids.any_id = live.k "
            f"GROUP BY {p_group}) AS named "
            f"LEFT JOIN {ids} AS every ON every.survivor = named.k "
            f"WHERE {has_remaps} > 0) AS u "
            f"ON u.k = {user}{p_join}",
        )

    def _text_dimension(self, name: str, source: _SpanSource, bind: Bind) -> str:
        """The text of dimension ``name`` on a span, ``''`` for none."""
        if name in _USER_NAMES:
            self._join_users(source, bind)
            if name == "user_id_type":
                return "ifNull(u.kind, '')"
            user = self._surviving_id(source, "user_id", USER_REMAP, bind)
            return f"if({user} = '{NIL_UUID}', '', if(ifNull(u.label, '') = '', {user}, u.label))"
        if name in _SESSION_NAMES:
            session = self._surviving_id(source, "session_id", SESSION_REMAP, bind)
            return f"if({session} = '{NIL_UUID}', '', {session})"
        # A sender writes these ids: one of another customer's prompt must not
        # give its name. What no organization owns is the product's own.
        owned = f"IN ('', {bind.named('prompt_owner', self.organization_id)})"
        if name == "prompt_label":
            label = source.column("ifNull(attributes['prompt_label_id'], '')")
            source.join(
                "prompt_labels",
                "LEFT JOIN (SELECT id, name FROM pg_model_hub_promptlabel "
                f"WHERE ifNull(organization_id, '') {owned}) AS pl "
                f"ON pl.id = {label}",
            )
            return "ifNull(pl.name, '')"
        if name in _PROMPT_NAMES:
            version = source.column("ifNull(prompt_version, '')")
            source.join(
                "prompts",
                "LEFT JOIN (SELECT v.id AS id, ifNull(t.name, '') AS name, "
                "ifNull(v.template_version, '') AS version "
                "FROM pg_model_hub_promptversion AS v "
                "INNER JOIN pg_model_hub_prompttemplate AS t "
                "ON t.id = v.original_template_id "
                f"WHERE ifNull(t.organization_id, '') {owned}) AS pv "
                f"ON pv.id = {version}",
            )
            name_sql = "ifNull(pv.name, '')"
            if name == "prompt_name":
                return name_sql
            return f"if({name_sql} = '', '', concat(pv.name, ' ', pv.version))"
        return source.column(_TEXT_COLUMNS[name])

    def _attribute_label(
        self, item: Mapping[str, Any], source: _SpanSource, bind: Bind
    ) -> str:
        key = validate_attribute_key(item.get("name") or item.get("id"))
        kind = item.get("attribute_type", "string")
        if kind not in ("number", "boolean", "string", "text"):
            raise InvalidMetricCombinationError(
                "Structured array/map attributes cannot be used as a dashboard breakdown."
            )
        held = source.column(f"attributes[{bind.text(key)}]")
        if kind == "boolean":
            return f"if({held} IS NULL, NULL, if({held} = true, '1', '0'))"
        return held

    @staticmethod
    def _attribute_group(item: Mapping[str, Any], label: str) -> str:
        """What the spans are grouped by for ``label`` of ``_attribute_label``."""
        numeric = item.get("attribute_type") == "number"
        return canonical_number_sql(label) if numeric else label

    def _span_breakdowns(self, source: _SpanSource, bind: Bind) -> list[str]:
        labels: list[str] = []
        for index, item in enumerate(self.breakdowns):
            if item.get("source", "traces") in ("datasets", "simulation"):
                continue
            kind = item.get("type", "system_metric")
            name = str(item.get("name") or item.get("id") or "")
            if kind == "custom_attribute":
                label = self._attribute_label(item, source, bind)
                source.outer.append(f"{label} IS NOT NULL")
                label = self._attribute_group(item, label)
            elif kind == "eval_metric":
                label = self._eval_breakdown(item, f"b{index}", source, bind)
            elif kind == "annotation_metric":
                label = self._annotation_breakdown(item, f"b{index}", source, bind)
            elif name.lower() == "tag":
                label = f"arrayJoin(arrayDistinct({source.column('tags')}))"
            elif name.lower() in _TEXT_NAMES:
                label = self._text_dimension(name.lower(), source, bind)
                if name.lower() == "user":
                    source.where.append(has_id_sql("user_id"))
                    source.outer.append(f"{label} != ''")
            elif name.lower() in _NUMERIC_COLUMNS:
                label = source.column(_NUMERIC_COLUMNS[name.lower()])
            elif item.get("property_id"):
                raise InvalidMetricCombinationError(
                    f"Unsupported cataloged system breakdown: {name}"
                )
            else:
                # An old widget may name a dimension that no longer exists.
                continue
            labels.append(label)
        return labels

    @staticmethod
    def _joined_label(labels: Sequence[str]) -> str | None:
        if len(labels) < 2:
            return labels[0] if labels else None
        parts = ", ' / ', ".join(f"ifNull(toString({label}), '')" for label in labels)
        return f"concat({parts})"

    # -- filters ---------------------------------------------------------------------------

    def _apply_span_filters(
        self, source: _SpanSource, filters: Iterable[Mapping[str, Any]], bind: Bind
    ) -> None:
        """Adds the filters of a trace read to ``source``."""
        for index, item in enumerate(filters):
            if item.get("source", "traces") not in _TRACE_SOURCES:
                continue
            kind = self._filter_type(item)
            if kind == "custom_attribute":
                predicate = self._attribute_filter(item, bind)
                if predicate:
                    source.where.append(predicate)
            elif kind in ("eval_metric", "annotation_metric") or self._presence_name(
                item
            ):
                self._membership(
                    source,
                    f"m{index}",
                    item,
                    source.column("project_id"),
                    source.column("trace_id"),
                    bind,
                )
            elif kind == "system_metric":
                predicate = self._system_filter(item, source, bind)
                if predicate:
                    source.outer.append(predicate)

    @staticmethod
    def _attribute_filter(item: Mapping[str, Any], bind: Bind) -> str | None:
        canonical = item.get("canonical_filter")
        if not isinstance(canonical, Mapping):
            # A filter saved before the canonical form.
            names = {value: key for key, value in _OPERATOR_ALIASES.items()}
            operator = str(item.get("operator") or "")
            if operator in ("str_contains", "str_not_contains"):
                operator = operator.removeprefix("str_")
            else:
                operator = names.get(operator, operator)
            value = item.get("value")
            if operator not in ("is_null", "is_not_null") and _is_blank(value):
                return None
            canonical = {
                "column_id": item.get("metric_name"),
                "filter_config": {
                    "filter_type": item.get("attribute_type", "string"),
                    "filter_op": operator,
                    "filter_value": value,
                },
            }
        return span_attribute_predicate(bind, canonical)

    def _system_filter(
        self, item: Mapping[str, Any], source: _SpanSource, bind: Bind
    ) -> str | None:
        name = self._filter_name(item)
        operator = str(item.get("operator") or "")
        operator = _OPERATOR_ALIASES.get(operator, operator)
        value = item.get("value")
        if name in ("tag", "tags"):
            test = self._tags_filter(source.column("tags"), operator, value, bind)
            if test:
                source.tag_tests[test] = self._tags_mark_filter(operator, value, bind)
            return test
        if name not in SYSTEM_METRICS:
            if item.get("property_id"):
                raise InvalidMetricCombinationError(
                    f"Unsupported cataloged system filter: {name}"
                )
            raise InvalidMetricCombinationError(
                f"'{name}' cannot be used as a dashboard filter."
            )
        present = operator in _PRESENCE_OPERATORS
        if not present and not operator.endswith("numeric") and _is_blank(value):
            return None
        if name in _TEXT_NAMES:
            label = self._text_dimension(name, source, bind)
            if present and name == "environment":
                # 'default' is what an unset environment is stored as.
                unset = f"{label} IN ('', 'default')"
                return unset if operator == "is_not_set" else f"NOT ({unset})"
            positive = _NEGATED.get(operator, operator)
            if positive in ("equal_to", "contains") and name in ("session", "user"):
                if name == "session":
                    same = self._one_of(label, SESSION_REMAP, value, bind)
                else:
                    # A user is picked by name; a link can carry the id.
                    user = self._surviving_id(source, "user_id", USER_REMAP, bind)
                    named = text_predicate(bind, label, positive, value)
                    by_id = self._one_of(user, USER_REMAP, value, bind)
                    same = f"({named}) OR ({by_id})"
                return f"({same})" if positive == operator else f"NOT ({same})"
            return text_predicate(bind, label, operator, value)
        column = source.column(_NUMERIC_COLUMNS[name])
        return number_predicate(bind, column, operator, value, name)

    @staticmethod
    def _tags_filter(tags: str, operator: str, value: Any, bind: Bind) -> str | None:
        if operator == "is_set":
            return f"notEmpty({tags})"
        if operator == "is_not_set":
            return f"empty({tags})"
        positive = {
            "equal_to": "contains",
            "not_equal_to": "not_contains",
            "str_contains": "contains",
            "str_not_contains": "not_contains",
        }.get(operator, operator)
        if positive not in ("contains", "not_contains"):
            raise InvalidMetricCombinationError(f"Unsupported tag filter: {operator}")
        if _is_blank(value):
            return None
        wanted = bind.texts(value if isinstance(value, (list, tuple)) else [value])
        held = f"arrayExists(tag -> indexOf({wanted}, tag) > 0, {tags})"
        return held if positive == "contains" else f"NOT ({held})"

    @staticmethod
    def _tags_mark_filter(operator: str, value: Any, bind: Bind) -> str:
        """``_tags_filter`` over the text of ``TAGS_MARK``, a JSON list."""
        if operator in ("is_set", "is_not_set"):
            # Not ``= '[]'``, which the server compares as a list, span by span.
            return f"{TAGS_MARK_SQL} {'' if operator == 'is_set' else 'NOT '}LIKE '[\"%'"
        without = operator in ("not_equal_to", "str_not_contains", "not_contains")
        word, joint = ("NOT LIKE", " AND ") if without else ("LIKE", " OR ")
        wanted = value if isinstance(value, (list, tuple)) else [value]
        tests = [
            f"{TAGS_MARK_SQL} {word} {bind.text(pattern)}"
            for tag in wanted
            for pattern in tag_patterns(str(tag))
        ]
        return f"({joint.join(tests)})"

    # -- membership: evals and annotations on a trace ----------------------------------------

    def _membership(
        self,
        source: Any,
        alias: str,
        item: Mapping[str, Any],
        project: str,
        trace: str,
        bind: Bind,
    ) -> None:
        """Keeps the rows whose trace has (or has not) a matching eval or
        annotation. ``source`` needs ``join`` and ``outer``."""
        name = self._presence_name(item)
        if name:
            constant = self._presence_constant(item)
            if constant is not None:
                if not constant:
                    source.outer.append("1 = 0")
                return
            wanted = self._presence_value(item, name)
            relation = (
                self._has_eval_sql(bind)
                if name == "has_eval"
                else self._has_annotation_sql(bind)
            )
        else:
            operator = _OPERATOR_ALIASES.get(
                str(item.get("operator") or ""), str(item.get("operator") or "")
            )
            # Without a value means no matching row at all, so the rows that do
            # have one are taken away.
            wanted = operator != "is_not_set"
            checked = {**item, "operator": operator if wanted else "is_set"}
            relation = (
                self._eval_filter_sql(checked, bind)
                if self._filter_type(item) == "eval_metric"
                else self._annotation_filter_sql(checked, bind)
            )
        kind = "SEMI" if wanted else "ANTI"
        source.join(
            alias,
            f"{kind} LEFT JOIN ({relation}) AS {alias} "
            f"ON {alias}.t = {trace} AND {alias}.p = {project}",
        )

    @staticmethod
    def _presence_value(item: Mapping[str, Any], name: str) -> bool:
        operator = _OPERATOR_ALIASES.get(
            str(item.get("operator")), item.get("operator")
        )
        value = item.get("value")
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            value = value.strip().lower() == "true"
        if operator not in ("equal_to", "not_equal_to") or not isinstance(value, bool):
            raise InvalidMetricCombinationError(
                f"{name} can only be compared with true or false"
            )
        return value if operator == "equal_to" else not value

    def _trace_owners(self, bind: Bind) -> str:
        """``(t, projects)``: which of the widget's projects hold a trace."""
        return (
            "SELECT trace_id AS t, groupUniqArray(project_id) AS projects FROM spans "
            f"WHERE {' AND '.join(self._scope(bind))} GROUP BY t"
        )

    def _has_eval_sql(self, bind: Bind) -> str:
        return (
            "SELECT owned.p AS p, owned.t AS t FROM (SELECT project_id AS p, trace_id AS t "
            f"FROM spans WHERE {' AND '.join(self._scope(bind))} GROUP BY p, t) AS owned "
            "SEMI LEFT JOIN (SELECT ifNull(trace_id, '') AS t FROM pg_tracer_eval_logger "
            f"WHERE {_ROW_LIVE} GROUP BY t) AS evaluated ON evaluated.t = owned.t"
        )

    def _has_annotation_sql(self, bind: Bind) -> str:
        """Traces annotated with every label of their project. The labels are
        frozen into the config, since they are part of a snapshot's identity."""
        labels = self.annotation_label_ids_by_project
        if labels is None or any(p not in labels for p in self.project_ids):
            raise InvalidMetricCombinationError(
                "Annotation completeness metadata is unavailable."
            )
        branches = [
            "SELECT p, t FROM ("
            + self._annotation_rows(
                bind,
                f"tracer_project_id = {bind.text(project)} "
                f"AND label_id IN {bind.texts(labels[project])}",
            )
            + f") AS done GROUP BY p, t HAVING uniqExact(label) = {len(labels[project])}"
            for project in dict.fromkeys(self.project_ids)
            if labels[project]
        ]
        if not branches:
            return "SELECT '' AS p, '' AS t FROM spans WHERE 1 = 0"
        return " UNION ALL ".join(branches)

    # -- annotations -------------------------------------------------------------------------

    def _annotation_rows(self, bind: Bind, where: str) -> str:
        """Live annotations of the widget's traces that match ``where``: ``p``
        and ``t`` (its project and trace), ``label``, ``value``, ``created_ns``.

        A row names a trace or only a span; the trace of a span is looked up.
        The project written on a row must be one that holds the trace, and a
        row without one counts only where a single project does.
        """
        if not self.organization_id:
            raise ValueError("annotations need their organization")
        organization = bind.named("organization_id", self.organization_id)
        scope = " AND ".join(self._scope(bind))
        rows = (
            "SELECT ifNull(label_id, '') AS label, ifNull(value, '') AS value, "
            "ifNull(trace_id, '') AS trace, ifNull(observation_span_id, '') AS span, "
            f"ifNull(tracer_project_id, '') AS stamp, {created_ns_sql()} AS created_ns "
            f"FROM pg_model_hub_score WHERE {_ROW_LIVE} "
            f"AND organization_id = {organization} AND {where}"
        )
        spans = (
            "SELECT span_id AS k, groupUniqArray(project_id) AS projects, "
            "any(trace_id) AS t, uniqExact(trace_id) AS traces FROM spans "
            f"WHERE {scope} GROUP BY k"
        )
        held = "if(a.trace != '', o.projects, if(ifNull(sp.traces, 0) = 1, sp.projects, []))"
        return (
            "SELECT a.label AS label, a.value AS value, a.created_ns AS created_ns, "
            f"if(a.stamp != '', a.stamp, {held}[1]) AS p, "
            "if(a.trace != '', a.trace, ifNull(sp.t, '')) AS t "
            f"FROM ({rows}) AS a "
            f"LEFT JOIN ({self._trace_owners(bind)}) AS o ON o.t = a.trace "
            f"LEFT JOIN ({spans}) AS sp ON sp.k = a.span "
            f"WHERE if(a.stamp != '', ifNull(indexOf({held}, a.stamp), 0) > 0, "
            f"ifNull(length({held}), 0) = 1)"
        )

    @staticmethod
    def _annotation_window() -> str:
        created = created_ns_sql()
        return f"{created} >= {{start_ns:Int64}} AND {created} < {{end_ns:Int64}}"

    def _annotation_type(self, item: Mapping[str, Any], label_id: str) -> str:
        """What the label's values are, from the label when the widget does not
        say. Only labels of the organization are read."""
        stored = item.get("output_type") or item.get("outputType")
        if stored:
            return str(stored).lower()
        from django.core.exceptions import ValidationError

        from model_hub.models.develop_annotations import AnnotationsLabels

        try:
            labels = AnnotationsLabels.no_workspace_objects.filter(
                id=label_id, deleted=False
            )
            if self.organization_id:
                labels = labels.filter(organization_id=self.organization_id)
            return str(labels.values_list("type", flat=True).first() or "").lower()
        except (TypeError, ValueError, ValidationError):
            return ""

    def _annotation_filter_sql(self, item: Mapping[str, Any], bind: Bind) -> str:
        label_id = str(item.get("metric_name") or "")
        shown = str(
            (item.get("canonical_filter") or {}).get("display_name")
            or item.get("display_name")
            or label_id
        )
        kind = self._annotation_type(item, label_id)
        if not kind:
            raise InvalidMetricCombinationError(
                f"'{shown}' is not a known annotation label, so it cannot be used "
                "as a dashboard filter."
            )
        operator, value = str(item.get("operator")), item.get("value")
        if kind in ("numeric", "number", "score", "star", "rating"):
            number = annotation_number_sql("value")
            matches = f"{number} IS NOT NULL"
            if operator != "is_set":
                matches += " AND " + number_predicate(
                    bind, number, operator, value, shown
                )
        elif kind in ("categorical", "choice", "choices"):
            chosen = annotation_choices_sql("value")
            matches = f"notEmpty({chosen})"
            if operator != "is_set":
                positive = _NEGATED.get(operator, operator)
                if positive not in ("equal_to", "contains", "str_contains"):
                    raise InvalidMetricCombinationError(
                        f"Unsupported categorical annotation filter operation: {operator}"
                    )
                wanted = bind.texts(
                    value if isinstance(value, (list, tuple)) else [value]
                )
                held = f"arrayExists(x -> indexOf({wanted}, x) > 0, {chosen})"
                matches += f" AND {held if positive == operator else f'NOT ({held})'}"
        elif kind in ("thumbs_up_down", "text", "string"):
            if operator in _RANGE_OPERATORS:
                raise InvalidMetricCombinationError(
                    "Range filters require numeric annotation output"
                )
            if kind == "thumbs_up_down":
                answer = annotation_vote_sql("value")
                matches = f"{answer} IN ('up', 'down')"
                if isinstance(value, (list, tuple)):
                    value = [
                        _THUMB_TOKENS.get(str(v).strip().lower(), v) for v in value
                    ]
                else:
                    value = _THUMB_TOKENS.get(str(value).strip().lower(), value)
            else:
                answer = "ifNull(JSONExtractString(value, 'text'), '')"
                matches = f"{answer} != ''"
            if operator != "is_set":
                matches += " AND " + text_predicate(bind, answer, operator, value)
        else:
            raise InvalidMetricCombinationError(
                f"'{shown}' annotations of type '{kind}' cannot be filtered on a dashboard."
            )
        where = f"label_id = {bind.text(label_id)} AND {self._annotation_window()} AND {matches}"
        return f"SELECT p, t FROM ({self._annotation_rows(bind, where)}) AS found GROUP BY p, t"

    def _annotation_label_sql(self, kind: str, column: str) -> str:
        if kind in ("categorical", "choice", "choices"):
            return f"arrayJoin({annotation_choices_sql(column)})"
        if kind == "thumbs_up_down":
            vote = annotation_vote_sql(column)
            return f"if({vote} = '', {_NOT_SET}, {vote})"
        if kind == "text":
            return f"ifNull(JSONExtractString({column}, 'text'), {_NOT_SET})"
        number = annotation_number_sql(column)
        digits = ", 1" if kind in ("numeric", "star") else ""
        return f"if({number} IS NULL, {_NOT_SET}, toString(round({number}{digits})))"

    def _annotation_breakdown(
        self, item: Mapping[str, Any], alias: str, source: _SpanSource, bind: Bind
    ) -> str:
        label_id = str(item.get("label_id") or item.get("name") or "")
        kind = self._annotation_type(item, label_id)
        rows = self._annotation_rows(bind, f"label_id = {bind.text(label_id)}")
        label = self._annotation_label_sql(kind, "found.value")
        source.join(
            alias,
            f"LEFT JOIN (SELECT p, t, {label} AS label FROM ({rows}) AS found "
            f"GROUP BY p, t, label) AS {alias} "
            f"ON {alias}.t = {source.column('trace_id')} "
            f"AND {alias}.p = {source.column('project_id')}",
        )
        return f"ifNull({alias}.label, {_NOT_SET})"

    def _annotation_metric(
        self, metric: Mapping[str, Any], filters: list[Row], bind: Bind
    ) -> Statement:
        """A label's answers over time, by when they were given."""
        aggregation = metric.get("aggregation", "avg")
        # A widget saved before these checks keeps the chart it always had.
        stored = bool(self.config.get("legacy_annotation_compatibility"))
        breakdown_error = annotation_breakdown_error([metric], self.breakdowns)
        if breakdown_error and not stored:
            raise InvalidMetricCombinationError(breakdown_error)
        if self.breakdowns and metric.get("source") in ("datasets", "simulation"):
            raise InvalidMetricCombinationError(
                "Annotation grouping in this builder requires the trace adapter."
            )
        label_id = str(metric.get("label_id") or metric.get("name") or "")
        kind = self._annotation_type(metric, label_id)
        aggregation_error = text_annotation_aggregation_error(kind, aggregation)
        if aggregation_error:
            if not stored:
                raise InvalidMetricCombinationError(aggregation_error)
            self._stored_aggregations[(label_id, aggregation)] = "count"
            aggregation = "count"

        start, end = self._window(bind)
        rows = self._annotation_rows(
            bind, f"label_id = {bind.text(label_id)} AND {self._annotation_window()}"
        )
        if kind in ("categorical", "choice"):
            aggregate = "count()"
        elif kind == "thumbs_up_down":
            vote = annotation_vote_sql("a.value")
            aggregate = f"countIf({vote} = 'up') * 100.0 / greatest(count(), 1)"
        elif kind == "text":
            aggregate = aggregate_sql(aggregation, "JSONExtractString(a.value, 'text')")
        else:
            aggregate = aggregate_sql(aggregation, annotation_number_sql("a.value"))

        source = _Relation(f"({rows}) AS a")
        self._trace_row_filters(source, filters, "a.p", "a.t", bind)
        label = None
        if self.breakdowns and not breakdown_error:
            label = self._annotation_label_sql(kind, "a.value")
        bucket = bucket_sql(self.granularity, "a.created_ns", start, end)
        return self._bucketed(source, bucket, label, aggregate, bind)

    def _trace_row_filters(
        self,
        source: _Relation,
        filters: Iterable[Mapping[str, Any]],
        project: str,
        trace: str,
        bind: Bind,
    ) -> None:
        """Filters for rows that belong to a trace but are not spans. A span
        filter keeps the rows whose trace has a root that passes all of them."""
        span_filters: list[Mapping[str, Any]] = []
        for index, item in enumerate(filters):
            if item.get("source", "traces") not in _TRACE_SOURCES:
                continue
            kind = self._filter_type(item)
            if kind in ("eval_metric", "annotation_metric") or self._presence_name(
                item
            ):
                self._membership(source, f"m{index}", item, project, trace, bind)
            elif kind in ("system_metric", "custom_attribute"):
                span_filters.append(item)
            else:
                raise InvalidMetricCombinationError(
                    "Unsupported annotation dashboard trace filter"
                )
        if span_filters:
            roots = _SpanSource(self._scope(bind), roots=True)
            self._apply_span_filters(roots, span_filters, bind)
            (p, t), body = roots.render(
                roots.column("project_id"), roots.column("trace_id")
            )
            source.join(
                "matching_roots",
                f"SEMI LEFT JOIN (SELECT {p} AS p, {t} AS t {body} GROUP BY p, t) AS mr "
                f"ON mr.t = {trace} AND mr.p = {project}",
            )

    # -- evals --------------------------------------------------------------------------------

    def _eval_template(self, item: Mapping[str, Any], fallback: Any) -> str:
        """The template id behind an eval picked by its name, its template or a
        project's own configuration, inside the organization only."""
        from tracer.utils.eval_helpers import resolve_eval_template_id
        from tracer.utils.property_registry import parse_property_registry_id

        property_id = str(item.get("property_id") or "")
        if not property_id:
            return str(
                resolve_eval_template_id(fallback, organization_id=self.organization_id)
            )
        try:
            decoded = parse_property_registry_id(property_id)
        except ValueError as exc:
            raise InvalidMetricCombinationError(
                "Invalid eval property identity."
            ) from exc
        definition, kind = decoded["metric_name"], decoded["property_kind"]
        found: Any = None
        if kind == "eval_config":
            from tracer.models.custom_eval_config import CustomEvalConfig

            configs = CustomEvalConfig.objects.filter(
                id=definition, deleted=False, eval_template__deleted=False
            )
            if self.organization_id:
                configs = configs.filter(project__organization_id=self.organization_id)
            if self.workspace_id:
                configs = configs.filter(project__workspace_id=self.workspace_id)
            if self.project_ids:
                configs = configs.filter(project_id__in=self.project_ids)
            found = configs.values_list("eval_template_id", flat=True).first()
        elif kind == "eval_template":
            from django.db.models import Q

            from model_hub.models.choices import OwnerChoices
            from model_hub.models.evals_metric import EvalTemplate

            templates = EvalTemplate.no_workspace_objects.filter(
                id=definition, deleted=False
            )
            if self.organization_id:
                # The shared system templates belong to no organization.
                templates = templates.filter(
                    Q(organization_id=self.organization_id)
                    | Q(organization_id__isnull=True, owner=OwnerChoices.SYSTEM.value)
                )
            found = templates.values_list("id", flat=True).first()
        elif kind == "eval":
            found = resolve_eval_template_id(
                definition, organization_id=self.organization_id
            )
        if not found:
            raise InvalidMetricCombinationError(
                "The selected evaluation is not available in this workspace."
            )
        return str(found)

    @staticmethod
    def _eval_output_type(item: Mapping[str, Any], template_id: str) -> str:
        """What the template's output is, from the template when not given."""
        stored = item.get("output_type") or item.get("outputType")
        if not stored:
            from django.core.exceptions import ValidationError

            from model_hub.models.evals_metric import EvalTemplate

            try:
                config = (
                    EvalTemplate.no_workspace_objects.filter(
                        id=template_id, deleted=False
                    )
                    .values_list("config", flat=True)
                    .first()
                )
            except (TypeError, ValueError, ValidationError):
                config = None
            stored = config.get("output") if isinstance(config, Mapping) else None
        resolved = str(stored or "SCORE").upper().replace("/", "_").replace(" ", "_")
        if resolved == "NUMERIC":
            return "SCORE"
        if resolved not in ("SCORE", "PASS_FAIL", "CHOICE", "CHOICES"):
            raise InvalidMetricCombinationError(
                f"Unsupported eval output type: {resolved}"
            )
        return resolved

    def _eval_rows(
        self,
        bind: Bind,
        template_id: str,
        *,
        until_end: bool = True,
        elect: str | None = None,
    ) -> str:
        """The successful runs of one eval in the workspace (or, without one, in
        the organization), wherever it ran: ``p`` and ``t`` (project and trace,
        ``''`` for none), ``source``, ``dataset``, ``created_ns``, ``score``,
        ``output_text`` and, per type, whether it has an output.

        A run on a trace counts only while one of the widget's projects holds
        that trace. ``elect`` keeps the newest run of a trace in each bucket of
        that expression, so a rerun replaces the earlier one.
        """
        if self.workspace_id:
            scope = f"workspace_id = {bind.named('workspace_id', self.workspace_id)}"
        elif self.organization_id:
            scope = f"organization_id = {bind.named('organization_id', self.organization_id)}"
        else:
            raise ValueError("evals need their workspace or organization")
        created = created_ns_sql()
        window = f"{created} >= {{start_ns:Int64}}"
        if until_end:
            window += f" AND {created} < {{end_ns:Int64}}"
        # The config is an object, or the text of one in rows of older versions.
        output = "doc, 'output', 'output'"
        inner = (
            "SELECT id, ifNull(source, '') AS source, "
            f"{created} AS created_ns, ifNull(JSONExtract(config, 'String'), config) AS doc "
            f"FROM pg_usage_apicalllog WHERE {scope} AND {_ROW_LIVE} "
            f"AND status = 'success' AND source_id = {bind.text(template_id)} AND {window}"
        )
        types = "".join(
            f", {eval_output_presence_expr(output, kind)} AS has_{kind.lower()}"
            for kind in ("SCORE", "PASS_FAIL", "CHOICE")
        )
        runs = (
            "SELECT id, source, created_ns, "
            "ifNull(JSONExtractString(doc, 'trace_id'), '') AS trace, "
            "ifNull(JSONExtractString(doc, 'project_id'), '') AS stamp, "
            "ifNull(JSONExtractString(doc, 'dataset_id'), '') AS dataset, "
            f"if({eval_has_structured_score(output)}, "
            f"JSONExtractFloat({output}, 'score'), JSONExtractFloat({output})) AS score, "
            f"ifNull(JSONExtractString({output}), '') AS output_text{types} "
            f"FROM ({inner}) AS logged"
        )
        owned = (
            "SELECT r.id AS id, r.source AS source, r.created_ns AS created_ns, "
            "r.dataset AS dataset, r.score AS score, r.output_text AS output_text, "
            "r.has_score AS has_score, r.has_pass_fail AS has_pass_fail, "
            "r.has_choice AS has_choice, r.trace AS t, "
            "if(r.trace = '', '', if(r.stamp != '', r.stamp, o.projects[1])) AS p "
            f"FROM ({runs}) AS r LEFT JOIN ({self._trace_owners(bind)}) AS o "
            "ON o.t = r.trace WHERE r.trace = '' OR if(r.stamp != '', "
            "ifNull(indexOf(o.projects, r.stamp), 0) > 0, "
            "ifNull(length(o.projects), 0) = 1)"
        )
        if elect is None:
            return owned
        return (
            "SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY "
            f"{elect}, p, if(t = '', concat('row:', id), t) "
            f"ORDER BY created_ns DESC, id DESC) AS newest FROM ({owned}) AS held) AS ranked "
            "WHERE newest = 1"
        )

    def _eval_predicate(
        self, item: Mapping[str, Any], alias: str, output_type: str, bind: Bind
    ) -> str:
        operator = _OPERATOR_ALIASES.get(
            str(item.get("operator") or ""), str(item.get("operator") or "")
        )
        value = item.get("value")
        kind = "choice" if output_type == "CHOICES" else output_type.lower()
        present = f"{alias}.has_{kind}"
        if operator == "is_set":
            return present
        if operator == "is_not_set":
            return f"NOT ifNull({present}, false)"
        if output_type == "SCORE":
            number = number_predicate(
                bind, f"{alias}.score", operator, value, self._filter_name(item)
            )
            return f"{present} AND {number}"
        if operator in _RANGE_OPERATORS:
            raise InvalidMetricCombinationError(
                "Range filters require numeric eval output"
            )
        if output_type == "PASS_FAIL":
            label = eval_label_sql(alias, output_type)
            return text_predicate(bind, label, operator, _pass_fail_value(value))
        return text_predicate(bind, f"{alias}.output_text", operator, value)

    def _eval_filter_sql(self, item: Mapping[str, Any], bind: Bind) -> str:
        """The traces with a run of the eval in the window that matches."""
        template_id = self._eval_template(item, item.get("metric_name", ""))
        output_type = self._eval_output_type(item, template_id)
        predicate = self._eval_predicate(item, "found", output_type, bind)
        return (
            f"SELECT p, t FROM ({self._eval_rows(bind, template_id)}) AS found "
            f"WHERE t != '' AND {predicate} GROUP BY p, t"
        )

    def _eval_breakdown(
        self, item: Mapping[str, Any], alias: str, source: _SpanSource, bind: Bind
    ) -> str:
        """Labels a span with the results of an eval on its trace. A run can
        finish after the window, so only its start bounds the runs."""
        template_id = self._eval_template(
            item, item.get("config_id") or item.get("label_id") or item.get("name")
        )
        output_type = self._eval_output_type(item, template_id)
        rows = self._eval_rows(bind, template_id, until_end=False)
        label = eval_label_sql("found", output_type)
        source.join(
            alias,
            f"LEFT JOIN (SELECT p, t, {label} AS label FROM ({rows}) AS found "
            f"WHERE t != '') AS {alias} ON {alias}.t = {source.column('trace_id')} "
            f"AND {alias}.p = {source.column('project_id')}",
        )
        return f"ifNull({alias}.label, {_NOT_SET})"

    def _eval_aggregate(self, metric: Mapping[str, Any], output_type: str) -> str:
        aggregation = metric.get("aggregation", "avg")
        if output_type in ("CHOICE", "CHOICES"):
            if aggregation == "count_distinct":
                return "uniqExactIf(e.output_text, e.output_text != '')"
            return "count()"
        passed = eval_pass_sql("e.score", "e.output_text")
        failed = f"NOT {passed}"
        counted = {
            "pass_rate": f"countIf({passed}) / nullIf(count(), 0)",
            "true_rate": f"countIf({passed}) / nullIf(count(), 0)",
            "fail_rate": f"countIf({failed}) / nullIf(count(), 0)",
            "pass_count": f"countIf({passed})",
            "fail_count": f"countIf({failed})",
        }
        if aggregation in counted:
            return counted[aggregation]
        return aggregate_sql(aggregation, self._eval_number(output_type))

    @staticmethod
    def _eval_number(output_type: str) -> str:
        """An eval run as a number, NULL when its output is none."""
        passed = eval_pass_sql("e.score", "e.output_text")
        if output_type == "PASS_FAIL":
            return f"if({passed}, 1.0, ifNull(e.score, 0))"
        text = "lower(e.output_text)"
        numeric = f"(e.has_score OR match(e.output_text, '{_NUMERIC_PATTERN_SQL}'))"
        return (
            f"multiIf(e.output_text = '', NULL, {text} IN {sql_str_set(EVAL_TRUTHY_OUTPUTS)}, "
            f"1.0, {text} IN {sql_str_set(EVAL_FALSY_OUTPUTS)}, 0.0, {numeric}, "
            "ifNull(e.score, toFloat64OrNull(e.output_text)), NULL)"
        )

    def _eval_metric(
        self, metric: Mapping[str, Any], filters: list[Row], bind: Bind
    ) -> Statement:
        """An eval's results over time, wherever it ran, by when it ran."""
        template_id = self._eval_template(
            metric, metric.get("config_id") or metric.get("name", "")
        )
        output_type = str(metric.get("output_type") or "SCORE").upper()
        start, end = self._window(bind)
        inner_bucket = bucket_sql(self.granularity, "created_ns", start, end)
        source = _Relation(
            f"({self._eval_rows(bind, template_id, elect=inner_bucket)}) AS e"
        )
        bucket = bucket_sql(self.granularity, "e.created_ns", start, end)
        roots = _EvalRoots(self, source, bind)
        labels = [
            self._eval_dimension(
                item, index, template_id, source, roots, inner_bucket, bucket, bind
            )
            for index, item in enumerate(self.breakdowns)
        ]
        self._eval_filters(
            filters, template_id, source, roots, inner_bucket, bucket, bind
        )
        roots.attach()

        if self.config.get("query_mode") == DISTRIBUTION_QUERY_MODE:
            if (
                output_type not in ("SCORE", "NUMERIC")
                or metric.get("aggregation", "avg") != "count"
                or labels
            ):
                raise InvalidMetricCombinationError(
                    "Score distributions need one numeric eval, count, no breakdowns."
                )
            return self._distribution(source, self._eval_number("SCORE"), bind)
        # The newest run is chosen per bucket, so these rows have no single
        # whole-window value: no period row is added.
        return self._bucketed(
            source,
            bucket,
            self._joined_label(labels),
            self._eval_aggregate(metric, output_type),
            bind,
            period=False,
        )

    def _companion(
        self,
        template_id: str,
        source: _Relation,
        inner_bucket: str,
        bucket: str,
        bind: Bind,
        aliases: dict[str, str],
    ) -> str:
        """Joins another eval's run on the same trace in the same bucket."""
        if template_id not in aliases:
            alias = aliases[template_id] = f"x{len(aliases)}"
            rows = self._eval_rows(bind, template_id, elect=inner_bucket)
            source.join(
                alias,
                f"LEFT JOIN (SELECT *, {inner_bucket} AS bucket, 1 AS matched "
                f"FROM ({rows}) AS other WHERE t != '') AS {alias} ON {alias}.t = e.t "
                f"AND {alias}.p = e.p AND {alias}.bucket = {bucket}",
            )
        return aliases[template_id]

    def _eval_dimension(
        self,
        item: Mapping[str, Any],
        index: int,
        template_id: str,
        source: _Relation,
        roots: _EvalRoots,
        inner_bucket: str,
        bucket: str,
        bind: Bind,
    ) -> str:
        kind = item.get("type", "system_metric")
        name = str(item.get("name") or item.get("id") or "").lower()
        if kind == "custom_attribute":
            label = self._attribute_label(item, roots.spans, bind)
            held = roots.column(self._attribute_group(item, label))
            return (
                f"if(ifNull(toString({held}), '') = '', {_NOT_SET}, toString({held}))"
            )
        if name in EVAL_SOURCE_DIMENSIONS:
            return f"if(e.source = '', {_NOT_SET}, e.source)"
        if name == EVAL_DATASET_DIMENSION:
            return (
                f"if(e.dataset != '', e.dataset, {_eval_source_label_sql('dataset')})"
            )
        if name == "project":
            return f"if(e.t != '', e.p, {_eval_source_label_sql('project')})"
        if kind == "eval_metric":
            other = self._eval_template(
                item, item.get("config_id") or item.get("label_id") or name
            )
            output_type = self._eval_output_type(item, other)
            if other == template_id:
                return eval_label_sql("e", output_type)
            alias = self._companion(
                other, source, inner_bucket, bucket, bind, roots.companions
            )
            return (
                f"if(ifNull({alias}.matched, 0) = 0, {_NOT_SET}, "
                f"{eval_label_sql(alias, output_type)})"
            )
        if name == "tag":
            # The whole list is one label: a row per tag would count a run twice.
            tags = roots.column(f"toJSONString({roots.spans.column('tags')})")
            return f"if(ifNull(r.matched, 0) = 0, {_NOT_SET}, {tags})"
        if name in SYSTEM_METRICS:
            text = name in _TEXT_NAMES
            inner = (
                self._text_dimension(name, roots.spans, bind)
                if text
                else roots.spans.column(_NUMERIC_COLUMNS[name])
            )
            label = roots.column(inner)
            if name == "user":
                source.outer.append(f"ifNull({label}, '') != ''")
                return label
            return f"if(ifNull(r.matched, 0) = 0, {_NOT_SET}, toString({label}))"
        if item.get("property_id"):
            raise InvalidMetricCombinationError(
                f"Unsupported cataloged system breakdown: {name}"
            )
        return _NOT_SET

    def _eval_filters(
        self,
        filters: Iterable[Mapping[str, Any]],
        template_id: str,
        source: _Relation,
        roots: _EvalRoots,
        inner_bucket: str,
        bucket: str,
        bind: Bind,
    ) -> None:
        for index, item in enumerate(filters):
            kind, name = self._filter_type(item), self._filter_name(item)
            operator = _OPERATOR_ALIASES.get(
                str(item.get("operator") or ""), str(item.get("operator") or "")
            )
            if kind == "annotation_metric" or self._presence_name(item):
                self._membership(source, f"m{index}", item, "e.p", "e.t", bind)
            elif kind == "eval_metric":
                other = self._eval_template(item, item.get("metric_name", ""))
                output_type = self._eval_output_type(item, other)
                alias = "e"
                if other != template_id:
                    alias = self._companion(
                        other, source, inner_bucket, bucket, bind, roots.companions
                    )
                    if operator != "is_not_set":
                        source.outer.append(f"ifNull({alias}.matched, 0) = 1")
                source.outer.append(
                    self._eval_predicate(item, alias, output_type, bind)
                )
            elif kind == "system_metric" and name in EVAL_SOURCE_DIMENSIONS:
                source.outer.append(
                    text_predicate(bind, "e.source", operator, item.get("value"))
                )
            elif kind == "system_metric" and name == EVAL_DATASET_DIMENSION:
                source.outer.append(self._dataset_name_filter(operator, item, bind))
            elif kind in ("system_metric", "custom_attribute"):
                if item.get("source", "traces") in _TRACE_SOURCES:
                    roots.filters.append(item)

    def _dataset_name_filter(
        self, operator: str, item: Mapping[str, Any], bind: Bind
    ) -> str:
        """Evals on datasets of that name. A deleted dataset still matches: its
        results outlive it."""
        if self.workspace_id:
            scope = f"workspace_id = {bind.named('workspace_id', self.workspace_id)}"
        else:
            scope = f"organization_id = {bind.named('organization_id', self.organization_id)}"
        positive = _NEGATED.get(operator, operator)
        named = text_predicate(bind, "ifNull(name, '')", positive, item.get("value"))
        negation = "" if positive == operator else "NOT "
        return (
            f"e.dataset {negation}IN "
            f"(SELECT id FROM pg_model_hub_dataset WHERE {scope} AND {named})"
        )

    # -- the statement around a source ------------------------------------------------------

    def _bucketed(
        self,
        source: Any,
        bucket: str,
        label: str | None,
        aggregate: str,
        bind: Bind,
        *,
        period: bool | None = None,
    ) -> Statement:
        """One row per bucket and label, and with ``period`` one more per label
        over the whole window."""
        period = self.include_period_aggregate if period is None else period
        (bucket, aggregate, *labels), body = source.render(
            bucket, aggregate, *([label] if label else [])
        )
        names = ["time_bucket"]
        shown = ""
        if labels:
            names.append("breakdown_value")
            shown = f", {labels[0]} AS breakdown_value"
        rows = (
            f"SELECT {bucket} AS time_bucket{shown}, {aggregate} AS value"
            f"{', 0 AS is_period_aggregate' if period else ''}\n{body}\n"
            f"GROUP BY {', '.join(names)}"
        )
        if period:
            whole = (
                f"SELECT 0 AS time_bucket{shown}, {aggregate} AS value, "
                f"1 AS is_period_aggregate\n{body}"
                + ("\nGROUP BY breakdown_value" if labels else "")
            )
            rows = f"SELECT * FROM (\n{rows}\nUNION ALL\n{whole}\n) AS both_rows"
        limit = bind.named("result_rows", self.max_result_rows() + 1, "UInt64")
        return f"{rows}\nORDER BY {', '.join(names)}\nLIMIT {limit}", bind.params

    @staticmethod
    def max_result_rows() -> int:
        return int(settings.DASHBOARD_TRACE_READ_MAX_RESULT_ROWS)

    def _top_values(
        self,
        source: _SpanSource,
        bucket: str,
        labels: Sequence[str],
        value: str,
        aggregation: str,
        rate: bool,
        bind: Bind,
    ) -> Statement:
        """The values seen most often, each its own series, and one for the rest."""
        from tracer.services.dashboard_group_by import grouped_span_sql

        if len(labels) != 1 or any(
            item.get("type") in ("eval_metric", "annotation_metric")
            for item in self.breakdowns
        ):
            raise InvalidMetricCombinationError(
                "Group by requires one scalar attribute or tag."
            )
        if not self.organization_id or not self.workspace_id:
            raise InvalidMetricCombinationError(
                "Group by requires an authorized workspace scope."
            )
        aggregate = aggregate_sql(aggregation, "group_metric_value")
        if rate:
            aggregate = rescale_rate_to_percent(aggregate, aggregation)
        (bucket, dimension, metric_value), body = source.render(
            bucket, labels[0], value
        )
        return grouped_span_sql(
            body=body,
            bucket=bucket,
            dimension=dimension,
            metric_value=metric_value,
            aggregate=aggregate,
            params=bind.params,
            limit=int(self.group_by["limit"]),
            max_rows=self.group_by_row_bound(),
            include_period_aggregate=self.include_period_aggregate,
        )

    def group_by_row_bound(self) -> int:
        """The most rows a group-by may return; refuses a window too long for it."""
        start, end = self.parse_time_range()
        if end <= start or end - start > timedelta(days=366):
            raise InvalidMetricCombinationError(
                "Group by requires a time window of at most 366 days."
            )
        seconds = {
            "minute": 60,
            "hour": 3_600,
            "day": 86_400,
            "week": 604_800,
            "month": 2_419_200,
        }[self.granularity]
        # Counts both partial buckets at the ends.
        buckets = math.ceil((end - start).total_seconds() / seconds) + 2
        rows = (buckets + int(self.include_period_aggregate)) * (
            int(self.group_by["limit"]) + 1
        )
        if rows > min(10_000, self.max_result_rows()):
            raise InvalidMetricCombinationError(
                "Choose a shorter time window or a coarser interval for Group by."
            )
        return rows

    @staticmethod
    def _distribution(source: _Relation, score: str, bind: Bind) -> Statement:
        """Counts of runs in equal score ranges from the lowest to the highest.
        Bucket -1 holds the runs without a score, so all buckets together are
        every run."""
        n = DISTRIBUTION_BUCKET_COUNT
        reached = " + ".join(
            f"if(score >= (low * {n - i} + high * {i}) / {n}, 1, 0)"
            for i in range(1, n)
        )
        (score,), body = source.render(score)
        return (
            "SELECT bucket_index, max(low) AS score_min, max(high) AS score_max, "
            "sum(runs) AS value FROM (SELECT runs, low, high, "
            f"multiIf(score IS NULL, -1, high = low, 0, {reached}) AS bucket_index FROM ("
            "SELECT score, runs, min(score) OVER () AS low, max(score) OVER () AS high "
            f"FROM (SELECT {score} AS score, count() AS runs {body} GROUP BY score) AS scored"
            ") AS bounded) AS placed GROUP BY bucket_index ORDER BY bucket_index",
            bind.params,
        )

    # -- the response -------------------------------------------------------------------------

    def format_results(  # type: ignore[override]
        self,
        metric_results: Iterable[tuple[Mapping[str, Any], list[Row]]],
        project_name_map: Mapping[str, str] | None = None,
        *,
        organization: Any = None,
        deadline: ReadDeadline | None = None,
        gate_breakdowns: bool = True,
    ) -> Row:
        results = list(metric_results)
        if gate_breakdowns:
            results = self.gate_breakdown_results(
                results, organization=organization, deadline=deadline
            )
        buckets = generate_time_buckets(*self.parse_time_range(), self.granularity)
        names = project_name_map or {}
        by_project = any(item.get("name") == "project" for item in self.breakdowns)

        def shown(label: str, count: int) -> str:
            """The label with its projects by name, and a name for what a span
            does not have: a legend entry without one cannot be read."""
            parts = [label]
            if by_project and names:
                parts = [names.get(part, part) for part in label.split(" / ")]
            elif count > 1:
                parts = self._label_parts(label, count) or parts
            return " / ".join(part or NOT_SET_LABEL for part in parts)

        published = []
        for info, rows in results:
            count = len(self._label_slots(info))
            series: dict[str, dict[str, Any]] = {}
            whole: dict[str, Any] = {}
            repeated: set[str] = set()
            has_whole = any(row.get("is_period_aggregate") for row in rows)
            is_annotation = info.get("type") == "annotation_metric"
            for row in rows:
                raw_val = row.get("breakdown_value", "total")
                raw = (
                    str(raw_val)
                    if is_annotation
                    else self._format_breakdown_label(raw_val)
                )
                name = shown(raw, count)
                value = _finite_rounded(row.get("value"))
                if row.get("is_period_aggregate"):
                    if name in whole:
                        repeated.add(name)
                    whole[name] = value
                else:
                    bucket = _bucket_key(row.get("time_bucket", ""))
                    _place_once(series.setdefault(name, {}), bucket, value)
            for name in repeated:
                # Two values under one name: their whole-window values do not add.
                whole.pop(name)
            series = series or {"total": {}}
            period = whole if has_whole else None
            if self.group_by:
                from tracer.services.dashboard_group_by import group_by_series_label

                whole = {group_by_series_label(k): v for k, v in whole.items()}
                series = rank_series(
                    {group_by_series_label(k): v for k, v in series.items()},
                    whole if has_whole else None,
                    last="other",
                )
                total = len(series)
            else:
                series, total = rank_and_cap_series(series, period)
            points = []
            for name, values in series.items():
                point: Row = {"name": name, "data": _filled(values, buckets)}
                if has_whole and name in whole:
                    point["aggregate_value"] = whole[name]
                points.append(point)
            unit = METRIC_UNITS.get(info.get("name", "")) or METRIC_UNITS.get(
                info.get("id", ""), ""
            )
            published.append(self._published(info, points, total, unit))
        return self._envelope(published)

    def format_distribution_results(
        self, metric_results: Iterable[tuple[Mapping[str, Any], list[Row]]]
    ) -> Row:
        published = []
        n = DISTRIBUTION_BUCKET_COUNT
        for info, rows in metric_results:
            counts = {int(row["bucket_index"]): int(row["value"]) for row in rows}
            scored = next((row for row in rows if int(row["bucket_index"]) >= 0), None)
            data: list[Row] = []
            if scored is not None:
                low, high = float(scored["score_min"]), float(scored["score_max"])
                # Unrounded: these are the edges the statement compared with.
                inner = [
                    (low * (n - i) + high * i) / n if high != low else low
                    for i in range(1, n)
                ]
                edges = [low, *inner, high]
                data = [
                    {
                        "bucket_start": edges[i],
                        "bucket_end": edges[i + 1],
                        "value": counts.get(i, 0),
                    }
                    for i in range(n)
                ]
            published.append(
                self._published(
                    {**info, "aggregation": "count"},
                    [{"name": "total", "data": data}],
                    1,
                    "",
                    unscored_count=counts.get(-1, 0),
                )
            )
        return self._envelope(published)

    # -- labels that hold a URL ------------------------------------------------------------------

    def _label_slots(self, metric_info: Mapping[str, Any]) -> list[tuple[str, str]]:
        """What each part of a breakdown label was read from: ``attribute``,
        ``column``, ``tag``, or ``other`` for what no span column can prove."""
        metric_type = metric_info.get("type") or "system_metric"
        if metric_type == "annotation_metric":
            return [("other", "annotation")]
        slots = []
        for item in self.breakdowns:
            if metric_type != "eval_metric" and item.get("source", "traces") in (
                "datasets",
                "simulation",
            ):
                continue
            kind = item.get("type", "system_metric")
            name = str(item.get("name") or item.get("id") or "")
            if kind == "custom_attribute":
                slots.append(("attribute", validate_attribute_key(name)))
            elif kind != "system_metric":
                slots.append(("other", name))
            elif name.lower() == "tag":
                slots.append(("tag", "tag"))
            elif name.lower() in _TEXT_COLUMNS and name.lower() != "project":
                slots.append(("column", name.lower()))
            else:
                slots.append(("other", name))
        return slots

    def gate_breakdown_results(
        self,
        metric_results: list[tuple[Any, list[Row]]],
        *,
        organization: Any = None,
        deadline: ReadDeadline | None = None,
        degrade_on_lookup_error: bool = False,
    ) -> list[tuple[Any, list[Row]]]:
        """Drops the rows whose label holds a URL that may not be shown.

        A URL is shown only when a trace it came from keeps its recordings. A
        label that cannot be traced back, or whose lookup failed, is dropped:
        never shown on doubt. With ``degrade_on_lookup_error`` the metric is
        marked degraded after a failed lookup, so a snapshot is not published.
        """
        from tracer.services.trajectdb.value_recording_gate import (
            decide_url_values,
            value_holds_a_url,
        )

        def holds_url(row: Mapping[str, Any]) -> bool:
            label = row.get("breakdown_value")
            return isinstance(label, str) and value_holds_a_url(label)

        plans: list[tuple[list[tuple[str, str]], dict[int, list[str]]] | None] = []
        for info, rows in metric_results:
            flagged = [row["breakdown_value"] for row in rows if holds_url(row)]
            if not self.breakdowns or not flagged:
                plans.append(None)
                continue
            slots = self._label_slots(info)
            wanted: dict[int, list[str]] = {}
            for label in flagged:
                for index, part in enumerate(
                    self._label_parts(label, len(slots)) or ()
                ):
                    if value_holds_a_url(part) and slots[index][0] != "other":
                        wanted.setdefault(index, []).append(part)
            plans.append((slots, wanted))

        start, end = self.parse_time_range()
        lookups = sum(len(plan[1]) for plan in plans if plan)
        done = 0
        memo: dict[Any, Any] = {}
        gated: list[tuple[Any, list[Row]]] = []
        for (info, rows), plan in zip(metric_results, plans, strict=True):
            if plan is None:
                gated.append((info, rows))
                continue
            slots, wanted = plan
            served: dict[int, frozenset[str]] = {}
            failed = False
            for index, values in wanted.items():
                kind, name = slots[index]
                source: dict[str, Any] = {"use_tag_array": True}
                if kind == "attribute":
                    source = {
                        "value_sql": "attributes[{sv_key:String}]",
                        "held_sql": "attributes[{sv_key:String}] IS NOT NULL",
                        "attribute_key": name,
                    }
                elif kind == "column":
                    column = _TEXT_COLUMNS[name]
                    source = {"value_sql": column, "held_sql": f"{column} != ''"}
                verdicts = decide_url_values(
                    values,
                    project_ids=self.project_ids,
                    window_start=start,
                    window_end=end,
                    # An eval can run long after the span it is about.
                    widen_on_miss=info.get("type") == "eval_metric",
                    organization=organization,
                    deadline=deadline,
                    memo=memo,
                    slice_window=True,
                    lookup_index=done,
                    lookup_count=lookups,
                    **source,
                )
                done += 1
                served[index] = verdicts.served
                failed = failed or verdicts.errored

            def shown(
                row: Row,
                parts_expected: int = len(slots),
                kept: Mapping[int, frozenset[str]] = served,
            ) -> bool:
                if not holds_url(row):
                    return True
                parts = self._label_parts(row["breakdown_value"], parts_expected)
                return parts is not None and all(
                    not value_holds_a_url(part) or part in kept.get(i, frozenset())
                    for i, part in enumerate(parts)
                )

            if failed and degrade_on_lookup_error:
                info = {
                    **info,
                    "query_complete": False,
                    "query_status": "degraded",
                    "query_error_code": "query_failed",
                }
            gated.append((info, [row for row in rows if shown(row)]))
        return gated

    @staticmethod
    def _label_parts(label: str, count: int) -> list[str] | None:
        """The parts of a joined label, None when they cannot be told apart."""
        parts = [label] if count == 1 else label.split(" / ")
        return parts if count and len(parts) == count else None


# -- dataset dashboards -------------------------------------------------------------------------

DATASET_METRIC_UNITS: dict[str, str] = {
    "row_count": "",
    "prompt_tokens": "tokens",
    "completion_tokens": "tokens",
    "total_tokens": "tokens",
    "response_time": "ms",
    "cell_error_rate": "%",
    "dataset": "",
    "eval_template": "",
    "column_name": "",
    "column_source": "",
    "cell_status": "",
}
_DATASET_NUMBERS = {
    "row_count": "1",
    "prompt_tokens": "c.prompt_tokens",
    "completion_tokens": "c.completion_tokens",
    "total_tokens": "ifNull(c.prompt_tokens, 0) + ifNull(c.completion_tokens, 0)",
    "response_time": "c.response_time",
    "cell_error_rate": "if(ifNull(c.status, '') = 'error', 1.0, 0.0)",
}
# ``eval_template`` is the older name of ``column_name``.
DATASET_BREAKDOWN_COLUMNS: dict[str, str] = {
    "dataset": "ifNull(d.name, '')",
    "eval_template": "ifNull(k.name, '')",
    "column_name": "ifNull(k.name, '')",
    "column_source": "ifNull(k.source, '')",
    "cell_status": "ifNull(c.status, '')",
}
DATASET_FILTER_COLUMNS = DATASET_BREAKDOWN_COLUMNS
DATASET_DIMENSION_SOURCES = frozenset({"datasets", "all", "both"})
_TRUE_TEXT = "('true', 'pass', 'passed', '1')"
_FALSE_TEXT = "('false', 'fail', 'failed', '0')"
_CELL_TEXT = "lower(ifNull(c.value, ''))"
# Rates are percentages here, unlike those of a trace eval.
_CELL_AGGREGATIONS = {
    "pass_rate": f"countIf({_CELL_TEXT} IN {_TRUE_TEXT}) * 100.0 / nullIf(count(), 0)",
    "fail_rate": f"countIf({_CELL_TEXT} IN {_FALSE_TEXT}) * 100.0 / nullIf(count(), 0)",
    "pass_count": f"countIf({_CELL_TEXT} IN {_TRUE_TEXT})",
    "fail_count": f"countIf({_CELL_TEXT} IN {_FALSE_TEXT})",
    "true_rate": f"countIf({_CELL_TEXT} IN ('true', '1')) * 100.0 / nullIf(count(), 0)",
}
_PASS_FAIL_AGGREGATIONS = ("pass_rate", "fail_rate", "pass_count", "fail_count")


def dataset_metric_filter_applies(
    item: Mapping[str, Any], *, dataset_workflow: bool
) -> bool:
    """Whether a metric's filter is about datasets. The flattened form defaults
    its source to traces, so the canonical one is asked."""
    source = (item.get("canonical_filter") or item).get("source")
    return source in DATASET_DIMENSION_SOURCES or (
        source in (None, "") and dataset_workflow
    )


def _cells_of_sql(datasets: str, *columns: str) -> str:
    """``columns`` of the cells of ``datasets``, a bound array or a subquery.

    The cells are ordered by id. Looked for among all, those of one dataset need
    more memory than a query has from some 100,000 cells on. So they are read by
    the ids in ``dataset_cell_ids``, which also has ids of cells that are deleted
    or have moved: ``dataset_id`` is asked of the cell again. ``id IN`` the ids
    walks all of them for each cell once anything is computed of it.

    The newest version of a cell is asked whether it is a tombstone, outside the
    read that picks it: asked next to the table, an older version could answer.
    """
    names = ("dataset_id", "_peerdb_is_deleted", *columns)
    read = ", ".join(f"cell.{name} AS {name}" for name in names)
    return (
        f"SELECT * FROM (SELECT {read} FROM (SELECT id FROM dataset_cell_ids "
        f"WHERE dataset_id IN {datasets} GROUP BY id) AS listed "
        "INNER JOIN pg_model_hub_cell AS cell ON cell.id = listed.id) AS found "
        f"WHERE dataset_id IN {datasets} AND {_NO_TOMBSTONE}"
    )


class DatasetQueryBuilder(WidgetQueryBuilder):
    """A widget over dataset cells, read from the PostgreSQL mirror."""

    UNITS = DATASET_METRIC_UNITS

    def __init__(self, query_config: Mapping[str, Any]) -> None:
        super().__init__(query_config)
        self.dataset_ids = [str(item) for item in query_config.get("dataset_ids") or ()]
        self._is_dataset_workflow = query_config.get("workflow") == "dataset"

    def metric_info(self, metric: Mapping[str, Any]) -> Row:
        info = super().metric_info(metric)
        if info["type"] == "system_metric":
            name = metric.get("id") or metric.get("name", "")
            info["aggregation"] = self._system_aggregation(name, info["aggregation"])
        return info

    @staticmethod
    def _system_aggregation(name: str, aggregation: str) -> str:
        if name == "row_count" and aggregation not in ("count", "sum"):
            return "count"
        if name in DATASET_BREAKDOWN_COLUMNS:
            return "count" if aggregation == "count" else "count_distinct"
        return aggregation

    def build_metric_query(self, metric: Mapping[str, Any]) -> Statement:
        bind = Bind()
        start, end = self.parse_time_range()
        source = _Relation(self._cells(bind, start, end))
        aggregate = self._aggregate(metric, source, bind)
        label = self._breakdown_sql()
        self._filter(metric, source, bind)
        prefix = ""
        if not self.dataset_ids and (summed := self._summed(aggregate)):
            aggregate, facts = summed
            prefix, source.relation = self._cell_groups(
                facts, source.outer, label, aggregate
            )
        bucket = bucket_sql(self.granularity, "c.created_ns", start, end)
        sql, params = DashboardQueryBuilder._bucketed(
            self, source, bucket, label, aggregate, bind, period=False
        )
        return (f"{prefix}{sql}" if prefix else sql), params

    max_result_rows = staticmethod(DashboardQueryBuilder.max_result_rows)

    # -- all cells of a workspace -------------------------------------------------------------
    #
    # On TrajectDB 1.14.2, ``pg_model_hub_cell`` stays on the low-memory columnar
    # fast path when ``deleted = false AND _peerdb_is_deleted = 0`` is bare,
    # live parent tables are pre-filtered via ``WITH`` + ``IN (SELECT id ...)``
    # (no LEFT JOIN across 500k cells), and ``GROUP BY`` names only bare columns.
    # Partitioning ``id`` into 2 ranges (``_RANGES``) keeps peak memory under
    # 512 MB even when ``pg_model_hub_cell`` has uncompacted segments
    # (``clean_deduped = false``). Strict dataset-bound parent integrity is
    # enforced fail-closed: ``live_cols`` and ``live_rows`` require
    # ``dataset_id IN live_ds``, all arms join ``live_cols`` on
    # ``k.id = c.column_id AND k.dataset_id = c.dataset_id``, and
    # ``bad_row_ids`` detects any cross-dataset ``(dataset_id, row_id)``
    # mismatch and routes affected ``row_id``s (plus ``deleted IS NULL`` rows)
    # through an exact ``INNER JOIN live_rows ON r.id = c.row_id AND
    # r.dataset_id = c.dataset_id`` arm.

    _RANGES: Final = ("8",)
    _GROUPED: Final = ("dataset_id", "column_id", "status")
    _INNER_CELL_COL: Final = re.compile(
        r"\bc\.(value|prompt_tokens|completion_tokens|response_time|status)\b"
    )
    _CELL_VALUE_COLS: Final = (
        "value",
        "prompt_tokens",
        "completion_tokens",
        "response_time",
    )

    @classmethod
    def _live_cell_ctes_and_arms(
        cls,
        *,
        live_ds: str,
        live_cols: str,
        live_rows: str,
        group_cols: Sequence[str],
        facts: Mapping[str, str] = (),
        extra_where: str = "",
    ) -> tuple[str, str]:
        """``(with_prefix, arms_union_sql)`` over live ``pg_model_hub_cell`` rows.

        Fail-closed on deleted, missing, or cross-dataset dataset, column, and
        row parents while preserving live cells whose ``row_id`` is NULL/empty
        or ``deleted`` is NULL. Callers must join the result against
        ``live_cols AS k ON k.id = c.column_id AND k.dataset_id = c.dataset_id``.
        """
        facts_map = dict(facts)
        inner_facts = [
            f"{inner_sql} AS {name}"
            for name, sql in facts_map.items()
            for inner_sql in (cls._INNER_CELL_COL.sub(r"\1", sql),)
        ]
        aliased_facts = [f"{sql} AS {name}" for name, sql in facts_map.items()]
        select_list = ", ".join([*group_cols, *inner_facts])
        group_by = ", ".join(group_cols)
        aliased_select = ", ".join(
            [*(f"c.{col} AS {col}" for col in group_cols), *aliased_facts]
        )
        aliased_group_by = ", ".join(f"c.{col}" for col in group_cols)
        used_values = [
            col
            for col in cls._CELL_VALUE_COLS
            if any(f"c.{col}" in sql for sql in facts_map.values())
        ]
        repair_cols = ", ".join(dict.fromkeys([*group_cols, "row_id", *used_values]))
        live = f"{_ROW_LIVE} AND {_NO_TOMBSTONE}"

        def range_pred(
            low: str | None,
            high: str | None,
            gate: str | None = None,
            table: str = "cell_gates",
        ) -> str:
            preds: list[str] = []
            if gate is None:
                if low:
                    preds.append(f"id >= '{low}'")
            elif low:
                preds.append(
                    f"id >= (SELECT if({gate} = '', '{low}', {gate}) FROM {table})"
                )
            else:
                preds.append(f"id >= (SELECT {gate} FROM {table})")
            if high:
                preds.append(f"id < '{high}'")
            return " AND ".join(preds)

        parents = (
            "AND dataset_id IN (SELECT id FROM live_ds) "
            "AND column_id IN (SELECT id FROM live_cols)"
        )
        edges: list[str | None] = [None, *cls._RANGES, None]
        parts = list(zip(edges, edges[1:], strict=False))
        bad_scans = " UNION ALL ".join(
            "SELECT dataset_id, row_id FROM pg_model_hub_cell "
            f"WHERE {range_pred(low, high)} AND deleted = false "
            f"AND _peerdb_is_deleted = 0{extra_where} {parents} "
            "AND row_id IN (SELECT id FROM live_rows) "
            "GROUP BY dataset_id, row_id"
            for low, high in parts
        )
        ctes = (
            f"WITH live_ds AS ({live_ds}), "
            f"live_cols AS ({live_cols}), "
            f"live_rows AS ({live_rows}), "
            "cell_stats AS ("
            "SELECT "
            "(SELECT count() FROM pg_model_hub_cell "
            "WHERE _peerdb_is_deleted = 0) AS cnt_live, "
            "(SELECT count() FROM pg_model_hub_cell "
            "WHERE deleted = false AND _peerdb_is_deleted = 0) AS cnt_f, "
            "(SELECT count() FROM pg_model_hub_cell "
            "WHERE deleted = true AND _peerdb_is_deleted = 0) AS cnt_t, "
            "(SELECT count() FROM pg_model_hub_cell "
            "WHERE _peerdb_is_deleted = 0 AND row_id > '') AS cnt_live_gt, "
            "concat(ifNull((SELECT max(id) FROM pg_model_hub_cell), ''), 'z') AS stop_id"
            "), cell_gates AS ("
            "SELECT "
            "if(cnt_live > cnt_live_gt, '', stop_id) AS br_gate, "
            "if(cnt_live > cnt_f + cnt_t, '', stop_id) AS nd_gate "
            "FROM cell_stats), "
            f"bad_row_ids AS (SELECT cr.row_id AS row_id FROM ({bad_scans}) AS cr "
            "LEFT ANTI JOIN live_rows AS r "
            "ON r.id = cr.row_id AND r.dataset_id = cr.dataset_id "
            "GROUP BY cr.row_id), "
            "bad_row_gate AS ("
            "SELECT if((SELECT count() FROM bad_row_ids) > 0, '', "
            "(SELECT stop_id FROM cell_stats)) AS bad_gate) "
        )

        arms: list[str] = []
        for low, high in parts:
            # Main columnar fast path: deleted = false and live same-dataset row_id
            # (guaranteed by NOT IN bad_row_ids).
            arms.append(
                f"SELECT {select_list} FROM pg_model_hub_cell "
                f"WHERE {range_pred(low, high)} AND deleted = false "
                f"AND _peerdb_is_deleted = 0{extra_where} {parents} "
                "AND row_id IN (SELECT id FROM live_rows) "
                "AND row_id NOT IN (SELECT row_id FROM bad_row_ids "
                "UNION ALL SELECT '' AS row_id) "
                f"GROUP BY {group_by}"
            )
            # Edge arm 1: live cells with NULL/empty row_id (skipped when none exist).
            arms.append(
                f"SELECT {select_list} FROM pg_model_hub_cell "
                f"WHERE {range_pred(low, high, 'br_gate')} AND {live}{extra_where} "
                f"AND (row_id IS NULL OR row_id = '') {parents} "
                f"GROUP BY {group_by}"
            )
            # Edge arm 2: deleted = false cells whose row_id had a cross-dataset
            # mismatch, joined strictly on (r.id = c.row_id AND r.dataset_id = c.dataset_id).
            arms.append(
                f"SELECT {aliased_select} FROM ("
                f"SELECT {repair_cols} FROM pg_model_hub_cell "
                f"WHERE {range_pred(low, high, 'bad_gate', 'bad_row_gate')} "
                f"AND deleted = false AND _peerdb_is_deleted = 0{extra_where} {parents} "
                "AND row_id IN (SELECT row_id FROM bad_row_ids)) AS c "
                "INNER JOIN live_rows AS r "
                "ON r.id = c.row_id AND r.dataset_id = c.dataset_id "
                f"GROUP BY {aliased_group_by}"
            )
            # Edge arm 3: deleted IS NULL cells with non-blank row_id, joined
            # strictly on (r.id = c.row_id AND r.dataset_id = c.dataset_id).
            arms.append(
                f"SELECT {aliased_select} FROM ("
                f"SELECT {repair_cols} FROM pg_model_hub_cell "
                f"WHERE {range_pred(low, high, 'nd_gate')} "
                f"AND deleted IS NULL AND _peerdb_is_deleted = 0{extra_where} {parents} "
                "AND row_id IN (SELECT id FROM live_rows)) AS c "
                "INNER JOIN live_rows AS r "
                "ON r.id = c.row_id AND r.dataset_id = c.dataset_id "
                f"GROUP BY {aliased_group_by}"
            )
        return ctes, " UNION ALL ".join(arms)

    @staticmethod
    def _summed(aggregate: str) -> tuple[str, dict[str, str]] | None:
        """``aggregate``, one of ``_aggregate``, over sums by dataset, column and
        status, and those sums by their name. ``None`` for what sums do not give."""
        facts = {"n": "count()"}

        def fact(sql: str) -> str:
            name = next((held for held, known in facts.items() if known == sql), None)
            if name is None:
                name = f"fact_{len(facts)}"
                facts[name] = sql
            return f"c.{name}"

        rate, by = aggregate, ""
        if rate.startswith("(") and rate.endswith(") * 100"):
            rate, by = rate[1 : -len(") * 100")], " * 100"
        if rate == "count()":
            return f"ifNull(sum({fact('count()')}), 0){by}", facts
        share = rate.endswith(" * 100.0 / nullIf(count(), 0)")
        counted_body = rate.removesuffix(" * 100.0 / nullIf(count(), 0)")
        if counted_body.startswith("countIf(") and counted_body.endswith(")"):
            test = counted_body[len("countIf(") : -1]
            if "c.value" in test:
                total = f"sum({fact(f'countIf({test})')})"
            else:
                total = f"sumIf({fact('count()')}, {test})"
            total = f"ifNull({total}, 0)"
            return (f"{total} * 100.0 / nullIf(sum(c.n), 0)" if share else total), facts
        plain = re.fullmatch(r"(sum|avg|min|max)\((.*)\)", rate, re.S)
        if not plain:
            return None
        name, number = plain[1], plain[2]
        if number in ("1", _DATASET_NUMBERS["cell_error_rate"]):
            if name == "avg":
                return f"sum(({number}) * c.n) / nullIf(sum(c.n), 0){by}", facts
            if name == "sum":
                return f"sum(({number}) * c.n){by}", facts
            return f"{name}({number}){by}", facts
        if name == "avg":
            total, held = fact(f"sum({number})"), fact(f"count({number})")
            return f"sum({total}) / nullIf(sum({held}), 0){by}", facts
        return f"{name}({fact(f'{name}({number})')}){by}", facts

    def _cell_groups(
        self,
        facts: Mapping[str, str],
        outer: Sequence[str],
        label: str | None = None,
        aggregate: str = "",
    ) -> tuple[str, str]:
        """``(with_prefix, relation)`` summing ``_cells`` on the columnar fast
        path by only the referenced grouping columns and ``created_at``. A cell
        without a live row, column or dataset is in none of the sums."""
        live = f"{_ROW_LIVE} AND {_NO_TOMBSTONE}"
        datasets = f"{live} AND workspace_id = {{workspace_id:String}}"
        created = created_ns_sql()
        asked = [test for test in outer if test.startswith(("k.source", "c.column_id = "))]
        columns = " AND ".join(
            [live, *(test.replace("c.column_id", "id").replace("k.", "") for test in asked)]
        )
        col_eq = [
            test.replace("c.column_id", "column_id")
            for test in outer
            if test.startswith("c.column_id = ")
        ]
        extra_where = f" AND {' AND '.join(col_eq)}" if col_eq else ""

        context = " ".join(filter(None, [aggregate, label or "", *outer]))
        need_d = "d." in context
        need_status = "c.status" in context

        group_keys: list[str] = ["dataset_id", "column_id"]
        if need_status:
            group_keys.append("status")
        group_cols = [*group_keys, "created_at"]

        ctes, arms = self._live_cell_ctes_and_arms(
            live_ds=f"SELECT id, name FROM pg_model_hub_dataset WHERE {datasets}",
            live_cols=(
                "SELECT id, dataset_id, name, source, source_id "
                f"FROM pg_model_hub_column WHERE {columns} "
                "AND dataset_id IN (SELECT id FROM live_ds)"
            ),
            live_rows=(
                f"SELECT id, dataset_id FROM pg_model_hub_row WHERE {live} "
                "AND id != '' AND dataset_id IN (SELECT id FROM live_ds)"
            ),
            group_cols=group_cols,
            facts=facts,
            extra_where=extra_where,
        )
        outer_cols = ", ".join(
            [*group_keys, f"{created} AS created_ns", *facts.keys()]
        )
        relation = (
            f"(SELECT {outer_cols} FROM ({arms}) AS raw_cells "
            f"WHERE {created} >= {{start_ns:Int64}} AND {created} < {{end_ns:Int64}}) AS c "
            "INNER JOIN live_cols AS k "
            "ON k.id = c.column_id AND k.dataset_id = c.dataset_id"
        )
        if need_d:
            relation += " INNER JOIN live_ds AS d ON d.id = c.dataset_id"
        return ctes, relation

    def _cells(self, bind: Bind, start: datetime, end: datetime) -> str:
        """The live cells of the authorized datasets that were made in the window,
        with their dataset (``d``) and column (``k``)."""
        bind.named("start_ns", to_ns(start), "Int64")
        bind.named("end_ns", to_ns(end), "Int64")
        scope = [f"{_ROW_LIVE} AND {_NO_TOMBSTONE}"]
        if self.dataset_ids:
            scope.append(
                f"id IN {bind.named('dataset_ids', self.dataset_ids, 'Array(String)')}"
            )
        if self.workspace_id:
            scope.append(
                f"workspace_id = {bind.named('workspace_id', self.workspace_id)}"
            )
        if len(scope) == 1:
            raise ValueError("a dataset dashboard needs its datasets or workspace")
        created = created_ns_sql()
        chosen = f"(SELECT id FROM pg_model_hub_dataset WHERE {' AND '.join(scope)})"
        numbers = ("prompt_tokens", "completion_tokens", "response_time")
        read = _cells_of_sql(
            chosen,
            "column_id",
            "row_id",
            "value",
            "status",
            "created_at",
            "deleted",
            *numbers,
        )
        cells = (
            "SELECT c_raw.dataset_id AS dataset_id, c_raw.column_id AS column_id, "
            "c_raw.value AS value, c_raw.status AS status, c_raw.created_ns AS created_ns, "
            f"{', '.join(f'c_raw.{n} AS {n}' for n in numbers)} FROM ("
            f"SELECT dataset_id, column_id, row_id, value, status, "
            f"{created} AS created_ns, {', '.join(numbers)} FROM ({read}) AS stored "
            f"WHERE {_ROW_LIVE} AND {created} >= {{start_ns:Int64}} "
            f"AND {created} < {{end_ns:Int64}}) AS c_raw "
            "LEFT JOIN ("
            f"SELECT id, dataset_id FROM pg_model_hub_row WHERE {_ROW_LIVE} "
            f"AND {_NO_TOMBSTONE} AND dataset_id IN {chosen}"
            ") AS r ON r.id = c_raw.row_id AND r.dataset_id = c_raw.dataset_id "
            "WHERE ifNull(c_raw.row_id, '') = '' OR ifNull(r.id, '') != ''"
        )
        return (
            f"({cells}) AS c INNER JOIN "
            f"(SELECT id, name FROM pg_model_hub_dataset WHERE {' AND '.join(scope)}) AS d "
            "ON d.id = c.dataset_id INNER JOIN "
            "(SELECT id, dataset_id, name, source, source_id FROM pg_model_hub_column "
            f"WHERE {_ROW_LIVE} AND {_NO_TOMBSTONE} AND dataset_id IN {chosen}) AS k "
            "ON k.id = c.column_id AND k.dataset_id = c.dataset_id"
        )

    def _aggregate(
        self, metric: Mapping[str, Any], source: _Relation, bind: Bind
    ) -> str:
        kind = metric.get("type", "system_metric")
        aggregation = metric.get("aggregation", "avg")
        if kind == "system_metric":
            name = metric.get("id") or metric.get("name", "")
            aggregation = self._system_aggregation(name, aggregation)
            if name in DATASET_BREAKDOWN_COLUMNS:
                label = DATASET_BREAKDOWN_COLUMNS[name]
                if aggregation == "count":
                    return f"countIf({label} != '')"
                return f"uniqExactIf({label}, {label} != '')"
            if name not in _DATASET_NUMBERS:
                raise ValueError(f"Unknown dataset system metric: {name}")
            aggregate = aggregate_sql(aggregation, _DATASET_NUMBERS[name])
            if name == "cell_error_rate":
                return rescale_rate_to_percent(aggregate, aggregation)
            return aggregate
        if kind == "eval_metric":
            source.outer.append("k.source = 'evaluation'")
            source.outer.append(
                f"k.source_id = {bind.text(metric.get('config_id', ''))}"
            )
            output_type = metric.get("output_type", "SCORE")
            if output_type == "PASS_FAIL":
                if aggregation not in (*_PASS_FAIL_AGGREGATIONS, "count"):
                    aggregation = "pass_rate"
                return self._text_aggregate(aggregation)
            if output_type in ("CHOICE", "CHOICES"):
                return self._text_aggregate(
                    "count_distinct" if aggregation == "count_distinct" else "count"
                )
            return self._number_aggregate(aggregation)
        if kind == "annotation_metric":
            label_id = metric.get("label_id", metric.get("config_id", ""))
            source.outer.append("k.source = 'annotation_label'")
            source.outer.append(f"k.source_id = {bind.text(label_id)}")
            output_type = str(metric.get("output_type") or "numeric").lower()
            error = text_annotation_aggregation_error(output_type, aggregation)
            if error:
                raise InvalidMetricCombinationError(error)
            if output_type == "thumbs_up_down":
                return self._text_aggregate(
                    "count" if aggregation == "count" else "true_rate"
                )
            if output_type in ("categorical", "text"):
                return self._text_aggregate(
                    "count_distinct" if aggregation == "count_distinct" else "count"
                )
            return self._number_aggregate(aggregation)
        if kind == "custom_column":
            column_id = metric.get("column_id", metric.get("config_id", ""))
            source.outer.append(f"c.column_id = {bind.text(column_id)}")
            if metric.get("data_type", "float") == "boolean":
                return self._text_aggregate(
                    "count" if aggregation == "count" else "true_rate"
                )
            return self._number_aggregate(aggregation)
        raise ValueError(f"Unknown metric type: {kind}")

    @staticmethod
    def _text_aggregate(aggregation: str) -> str:
        return _CELL_AGGREGATIONS.get(aggregation) or aggregate_sql(
            aggregation, "c.value"
        )

    @staticmethod
    def _number_aggregate(aggregation: str) -> str:
        if aggregation in _CELL_AGGREGATIONS:
            aggregation = "avg"
        return aggregate_sql(aggregation, "toFloat64OrNull(c.value)")

    def _breakdown_sql(self) -> str | None:
        if not self.breakdowns:
            return None
        item = self.breakdowns[0]
        if (
            not self._is_dataset_workflow
            and item.get("source") not in DATASET_DIMENSION_SOURCES
        ):
            return None
        if item.get("type", "system_metric") != "system_metric":
            raise InvalidMetricCombinationError(
                "Dataset breakdowns do not support this property type."
            )
        name = item.get("name", "")
        if name not in DATASET_BREAKDOWN_COLUMNS:
            raise InvalidMetricCombinationError(
                f"Unsupported dataset breakdown dimension: {name}"
            )
        return DATASET_BREAKDOWN_COLUMNS[name]

    def _filter(self, metric: Mapping[str, Any], source: _Relation, bind: Bind) -> None:
        filters = [
            item
            for item in self.global_filters
            if self._is_dataset_workflow
            or item.get("source") in DATASET_DIMENSION_SOURCES
        ]
        filters += [
            item
            for item in metric.get("filters", [])
            if dataset_metric_filter_applies(
                item, dataset_workflow=self._is_dataset_workflow
            )
        ]
        for item in filters:
            if item.get("metric_type", "") != "system_metric":
                raise InvalidMetricCombinationError(
                    "Dataset filters do not support this property type."
                )
            name = item.get("metric_name", "")
            if name not in DATASET_FILTER_COLUMNS:
                raise InvalidMetricCombinationError(
                    f"Unsupported dataset filter dimension: {name}"
                )
            operator = str(item.get("operator") or "")
            value = item.get("value")
            if operator in _PRESENCE_OPERATORS or not _is_blank(value):
                source.outer.append(
                    text_predicate(bind, DATASET_FILTER_COLUMNS[name], operator, value)
                )


# -- simulation dashboards --------------------------------------------------------------------------


def _persona_sql(field: str) -> str:
    # Stored as the text of a Python dict, with single quotes.
    persona = "JSONExtractString(c.call_metadata, 'row_data', 'persona')"
    return (
        f"ifNull(JSONExtractString(replaceAll({persona}, '\\'', '\"'), '{field}'), '')"
    )


_PERSONA_NAME_SQL = (
    f"if({_persona_sql('name')} != '', {_persona_sql('name')}, "
    "ifNull(JSONExtractString(c.call_metadata, 'row_data', 'persona'), ''))"
)
_RUN_TEST_SQL = "ifNull(rt.name, '')"
_AGENT_SQL = "ifNull(ag.agent_name, '')"
_SIMULATION_TEXTS: dict[str, str] = {
    # The same thing under the name users see and the name it has in the store.
    "simulation": _RUN_TEST_SQL,
    "run_test": _RUN_TEST_SQL,
    "scenario": "ifNull(sc.name, '')",
    "scenario_type": "ifNull(sc.scenario_type, '')",
    "agent_definition": _AGENT_SQL,
    "agent_version": (
        f"concat({_AGENT_SQL}, ' v', toString(ifNull(av.version_number, 0)))"
    ),
    "persona": _PERSONA_NAME_SQL,
    "call_type": "ifNull(c.simulation_call_type, '')",
    "status": "ifNull(c.status, '')",
    "ended_reason": "ifNull(c.ended_reason, '')",
    "test_execution": "ifNull(c.test_execution_id, '')",
    **{
        f"persona_{field}": _persona_sql(field)
        for field in (
            "gender",
            "age_group",
            "location",
            "profession",
            "personality",
            "communication_style",
            "accent",
            "language",
            "conversation_speed",
        )
    },
}


def _component_latency_sql(field: str) -> str:
    return f"JSONExtractFloat(c.customer_latency_metrics, 'systemMetrics', '{field}')"


# A number's value on one call, NULL for none, so an average skips the call.
_SIMULATION_NUMBERS: dict[str, str] = {
    "duration": "c.duration_seconds",
    "response_time": "c.response_time_ms",
    "agent_latency": "c.avg_agent_latency_ms",
    "stt_latency": _component_latency_sql("transcriber"),
    "tts_latency": _component_latency_sql("voice"),
    "llm_latency": _component_latency_sql("model"),
    "total_cost": "c.cost_cents",
    "stt_cost": "c.stt_cost_cents",
    "llm_cost": "c.llm_cost_cents",
    "tts_cost": "c.tts_cost_cents",
    "customer_cost": "c.customer_cost_cents",
    "overall_score": "c.overall_score",
    "message_count": "c.message_count",
    "user_interruptions": "c.user_interruption_count",
    "user_interruption_rate": "c.user_interruption_rate",
    "ai_interruptions": "c.ai_interruption_count",
    "ai_interruption_rate": "c.ai_interruption_rate",
    "user_wpm": "c.user_wpm",
    "bot_wpm": "c.bot_wpm",
    "talk_ratio": "c.talk_ratio",
    "stop_time_after_interruption": "c.avg_stop_time_after_interruption_ms",
}
_SIMULATION_METRICS: dict[str, str] = {
    **_SIMULATION_NUMBERS,
    "call_count": "1",
    "success_rate": "if(ifNull(c.status, '') = 'completed', 1.0, 0.0)",
    "failure_rate": "if(ifNull(c.status, '') IN ('failed', 'cancelled'), 1.0, 0.0)",
    # Stored as agent time over customer time; shown as the agent's share.
    "talk_ratio": "if(c.talk_ratio > 0, c.talk_ratio / (c.talk_ratio + 1) * 100, NULL)",
}
_SIMULATION_RATES = frozenset({"success_rate", "failure_rate"})
SIMULATION_STRING_DIMENSIONS = frozenset(_SIMULATION_TEXTS)
SIMULATION_BREAKDOWN_COLUMNS = _SIMULATION_TEXTS
SIMULATION_FILTER_COLUMNS: dict[str, str] = {**_SIMULATION_TEXTS, **_SIMULATION_NUMBERS}
SIMULATION_METRIC_UNITS: dict[str, str] = {
    "call_count": "",
    "success_rate": "%",
    "failure_rate": "%",
    "duration": "s",
    "overall_score": "",
    "message_count": "",
    "user_interruptions": "",
    "ai_interruptions": "",
    "talk_ratio": "%",
    **dict.fromkeys(("user_interruption_rate", "ai_interruption_rate"), "/min"),
    **dict.fromkeys(("user_wpm", "bot_wpm"), "wpm"),
    **dict.fromkeys(
        (
            "response_time",
            "agent_latency",
            "stt_latency",
            "tts_latency",
            "llm_latency",
            "stop_time_after_interruption",
        ),
        "ms",
    ),
    **dict.fromkeys(
        ("total_cost", "stt_cost", "llm_cost", "tts_cost", "customer_cost"), "cents"
    ),
    **dict.fromkeys(sorted(_SIMULATION_TEXTS), ""),
}
# The columns of a call the metrics read. The mirror adds the ones the schema
# pack does not declare when the first call that has them arrives.
_CALL_COLUMNS = (
    "test_execution_id",
    "scenario_id",
    "agent_version_id",
    "simulation_call_type",
    "status",
    "ended_reason",
    "duration_seconds",
    "response_time_ms",
    "cost_cents",
    "overall_score",
    "avg_agent_latency_ms",
    "customer_latency_metrics",
    "stt_cost_cents",
    "llm_cost_cents",
    "tts_cost_cents",
    "customer_cost_cents",
    "message_count",
    "user_interruption_count",
    "user_interruption_rate",
    "ai_interruption_count",
    "ai_interruption_rate",
    "user_wpm",
    "bot_wpm",
    "talk_ratio",
    "avg_stop_time_after_interruption_ms",
    "call_metadata",
    "eval_outputs",
)


def _sql_texts(values: Iterable[str]) -> str:
    """An ``IN`` list of the scoring module's own constants, never of input."""
    escaped = (str(value).replace("\\", "\\\\").replace("'", "\\'") for value in values)
    return "(" + ", ".join(f"'{value}'" for value in escaped) + ")"


def _json_text(document: str, *path: str) -> str:
    """What PostgreSQL's ``->>`` gives: text as it is, anything else as JSON."""
    arguments = ", ".join([document, *(f"'{key}'" for key in path)])
    raw = f"JSONExtractRaw({arguments})" if path else document
    text = (
        f"JSONExtractString({arguments})"
        if path
        else f"JSONExtract({document}, 'String')"
    )
    return (
        f"multiIf(JSONType({arguments}) = 'String', {text}, "
        f"JSONType({arguments}) = 'Null', NULL, {raw})"
    )


def _folded(expression: str) -> str:
    return f"lower(trimBoth(ifNull({expression}, '')))"


def _stored_score_sql(spec: Any) -> str:
    """The number an eval output stands for, 0 to 1, NULL when it is none.
    The twin of ``cell_expressions`` in simulate's run result queries."""
    from simulate.services.run_results_v3_expressions import (
        MAX_SCORE_TEXT_LENGTH,
        RANGE_CHECKED_TEXT_PATTERN,
        SCORE_MAGNITUDE_RANGE,
    )
    from simulate.services.run_results_v3_scoring import score_tokens

    answers = ", ".join(
        _json_text("out", key)
        for key in ("score", "result", "output", "choice", "value")
    )
    text = _folded(f"coalesce({answers}, {_json_text('out')})")
    pattern = RANGE_CHECKED_TEXT_PATTERN.replace("\\", "\\\\").replace("'", "\\'")
    low, high = SCORE_MAGNITUDE_RANGE
    number = f"toFloat64OrNull({text})"
    in_range = (
        f"(length({text}) <= {MAX_SCORE_TEXT_LENGTH} AND match({text}, '{pattern}') "
        f"AND (NOT match(splitByChar('e', {text})[1], '[1-9]') "
        f"OR ifNull(abs({number}) >= {float(low)!r} AND abs({number}) <= {float(high)!r}, false)))"
    )
    if spec is not None and spec.output_type == "pass_fail":
        converted = f"if({number} > 0.0, 1.0, 0.0)"
    else:
        converted = (
            f"least(greatest(if({number} > 1.0, {number} / 100.0, {number}), 0.0), 1.0)"
        )
    numeric = f"if({in_range}, {converted}, NULL)"
    positive, negative = score_tokens(spec)
    scored = (
        f"multiIf({text} IN {_sql_texts(positive)}, 1.0, "
        f"{text} IN {_sql_texts(negative)}, 0.0, {numeric})"
    )
    if spec is not None:
        return scored
    return (
        "multiIf(JSONType(out) = 'Object', if(JSONType(out, 'score') IN "
        f"{_JSON_NUMBERS}, {numeric}, NULL), {scored})"
    )


def _eval_cell_sql(spec: Any) -> tuple[str, str, str]:
    """``(score, passed, failed)`` over ``entry`` (an eval's stored result) and
    ``out`` (its output)."""
    from simulate.services.run_results_v3_scoring import NATIVE_FAILED, NATIVE_PASSED

    answer = _folded(_json_text("out"))
    if spec is None:
        return (
            _stored_score_sql(None),
            f"{answer} IN {_sql_texts(NATIVE_PASSED)}",
            f"{answer} IN {_sql_texts(NATIVE_FAILED)}",
        )
    failure = "JSONExtractRaw(out, 'failure')"
    passed = f"({answer} = 'passed' OR {failure} = 'false')"
    failed = f"({answer} = 'failed' OR {failure} = 'true')"
    if spec.output_type != "pass_fail":
        verdict = f"{_folded(_json_text('entry', 'output_type'))} IN ('pass/fail', 'pass_fail')"
        passed, failed = f"({passed} AND {verdict})", f"({failed} AND {verdict})"
    if spec.threshold is None:
        return f"multiIf({passed}, 1.0, {failed}, 0.0, NULL)", passed, failed

    raw = _stored_score_sql(spec)
    if spec.output_type == "pass_fail":
        above, below = f"ifNull(({raw}) > 0.0, false)", f"ifNull(({raw}) <= 0.0, false)"
    else:
        threshold = repr(float(spec.threshold))
        above = f"ifNull(({raw}) >= {threshold}, false)"
        below = f"ifNull(({raw}) < {threshold}, false)"
    if spec.reverse_output:
        above, below, raw = below, above, f"(1.0 - ({raw}))"
    return (
        f"multiIf({passed}, 1.0, {failed}, 0.0, {raw})",
        f"multiIf({passed}, true, {failed}, false, {above})",
        f"multiIf({failed}, true, {passed}, false, {below})",
    )


_CHOICE_LABELS_SQL = (
    "arrayFilter(x -> x != '', arrayMap(x -> trimBoth(ifNull(JSONExtract(x, 'String'), '')), "
    "multiIf(JSONType(out) = 'Array', JSONExtractArrayRaw(out), "
    "JSONType(out, 'choices') = 'Array', JSONExtractArrayRaw(out, 'choices'), "
    "JSONType(out) = 'Object' AND NOT JSONHas(out, 'choices'), "
    "[JSONExtractRaw(out, 'choice')], JSONType(out) = 'String', [out], [])))"
)


def _is_uuid(value: Any) -> bool:
    try:
        UUID(str(value))
    except (TypeError, ValueError):
        return False
    return True


class SimulationQueryBuilder(WidgetQueryBuilder):
    """A widget over simulated calls, read from the PostgreSQL mirror."""

    UNITS = SIMULATION_METRIC_UNITS
    max_result_rows = staticmethod(DashboardQueryBuilder.max_result_rows)

    def __init__(self, query_config: Mapping[str, Any]) -> None:
        super().__init__(query_config)
        self.agent_definition_ids = [
            str(item) for item in query_config.get("agent_definition_ids") or ()
        ]

    def metric_info(self, metric: Mapping[str, Any]) -> Row:
        info = super().metric_info(metric)
        info["aggregation"] = self._aggregation(metric)
        return info

    @staticmethod
    def _aggregation(metric: Mapping[str, Any]) -> str:
        """The aggregation that is applied, which the response names too."""
        aggregation = metric.get("aggregation", "avg")
        kind = metric.get("type", "system_metric")
        if kind == "system_metric":
            name = metric.get("id") or metric.get("name", "")
            if name == "call_count" and aggregation not in ("count", "sum"):
                return "count"
            if name in SIMULATION_STRING_DIMENSIONS:
                return "count" if aggregation == "count" else "count_distinct"
        elif kind == "eval_metric":
            output_type = metric.get("output_type", "SCORE")
            if output_type == "PASS_FAIL":
                known = (*_PASS_FAIL_AGGREGATIONS, "count")
                return aggregation if aggregation in known else "pass_rate"
            if output_type in ("CHOICE", "CHOICES"):
                return "count_distinct" if aggregation == "count_distinct" else "count"
        return aggregation

    def build_metric_query(self, metric: Mapping[str, Any]) -> Statement:
        kind = metric.get("type", "system_metric")
        if kind not in ("system_metric", "eval_metric"):
            raise ValueError(f"Unknown simulation metric type: {kind}")
        bind = Bind()
        start, end = self.parse_time_range()
        source = _Relation(self._calls(bind, start, end))
        label = self._breakdown_sql()
        self._filter([*self.global_filters, *metric.get("filters", [])], source, bind)
        bucket = bucket_sql(self.granularity, "c.created_ns", start, end)
        if kind == "eval_metric":
            return self._eval_metric(metric, source, bucket, label, bind)
        return DashboardQueryBuilder._bucketed(
            self,
            source,
            bucket,
            label,
            self._system_aggregate(metric),
            bind,
            period=False,
        )

    def _calls(self, bind: Bind, start: datetime, end: datetime) -> str:
        """The live calls of the workspace that were made in the window, with
        their scenario, agent and run. A call has no workspace of its own: it is
        in that of its scenario."""
        if not self.workspace_id:
            raise ValueError("a simulation dashboard needs its workspace")
        workspace = bind.named("workspace_id", self.workspace_id)
        bind.named("start_ns", to_ns(start), "Int64")
        bind.named("end_ns", to_ns(end), "Int64")
        created = created_ns_sql()
        agents = ""
        kind = "LEFT"
        if self.agent_definition_ids:
            kind = "INNER"
            agents = (
                f" AND agent_definition_id IN {bind.texts(self.agent_definition_ids)}"
            )
        return (
            f"(SELECT {', '.join(_CALL_COLUMNS)}, {created} AS created_ns "
            f"FROM pg_simulate_call_execution WHERE {_ROW_LIVE} "
            f"AND {created} >= {{start_ns:Int64}} AND {created} < {{end_ns:Int64}}) AS c "
            "INNER JOIN (SELECT id, name, scenario_type FROM pg_simulate_scenarios "
            f"WHERE {_ROW_LIVE} AND workspace_id = {workspace}) AS sc ON sc.id = c.scenario_id "
            f"{kind} JOIN (SELECT id, agent_definition_id, version_number "
            f"FROM pg_simulate_agent_version WHERE {_ROW_LIVE}{agents}) AS av "
            "ON av.id = c.agent_version_id "
            f"LEFT JOIN (SELECT id, agent_name FROM pg_simulate_agent_definition WHERE {_ROW_LIVE}) "
            "AS ag ON ag.id = av.agent_definition_id "
            f"LEFT JOIN (SELECT id, run_test_id FROM pg_simulate_test_execution WHERE {_ROW_LIVE}) "
            "AS te ON te.id = c.test_execution_id "
            f"LEFT JOIN (SELECT id, name FROM pg_simulate_run_test WHERE {_ROW_LIVE}) "
            "AS rt ON rt.id = te.run_test_id"
        )

    def _system_aggregate(self, metric: Mapping[str, Any]) -> str:
        name = metric.get("id") or metric.get("name", "")
        aggregation = self._aggregation(metric)
        if name in _SIMULATION_TEXTS:
            label = _SIMULATION_TEXTS[name]
            if aggregation == "count":
                return f"countIf({label} != '')"
            return f"uniqExactIf({label}, {label} != '')"
        if name not in _SIMULATION_METRICS:
            raise ValueError(f"Unknown simulation system metric: {name}")
        aggregate = aggregate_sql(aggregation, _SIMULATION_METRICS[name])
        if name in _SIMULATION_RATES:
            return rescale_rate_to_percent(aggregate, aggregation)
        return aggregate

    def _eval_binding(self, metric: Mapping[str, Any]) -> tuple[str, Any]:
        """The key an eval's results are stored under, and its configuration."""
        from simulate.models.eval_config import SimulateEvalConfig
        from tracer.utils.property_registry import parse_property_registry_id

        chosen = (
            metric.get("config_id") or metric.get("id") or metric.get("name", "") or ""
        )
        key = str(metric.get("eval_key") or "")
        property_id = str(metric.get("property_id") or "")
        if key and not _is_uuid(key):
            return key, None
        if not key and not property_id and not _is_uuid(chosen):
            return str(chosen), None

        configs = SimulateEvalConfig.objects.select_related("eval_template").filter(
            deleted=False, run_test__deleted=False
        )
        if self.organization_id:
            configs = configs.filter(run_test__organization_id=self.organization_id)
        if self.workspace_id:
            configs = configs.filter(run_test__workspace_id=self.workspace_id)
        if self.agent_definition_ids:
            configs = configs.filter(
                run_test__agent_definition_id__in=self.agent_definition_ids
            )
        if key:
            return key, configs.filter(id=key).first()
        if property_id:
            try:
                decoded = parse_property_registry_id(property_id)
            except ValueError as exc:
                raise InvalidMetricCombinationError(
                    "Invalid simulation eval property identity."
                ) from exc
            column = {
                "eval_config": "id",
                "eval_template": "eval_template_id",
                "eval": "eval_template_id",
            }.get(decoded["property_kind"])
            found = (
                list(configs.filter(**{column: decoded["metric_name"]})[:2])
                if column
                else []
            )
        else:
            # Before the registry a widget named the eval's template.
            found = list(configs.filter(eval_template_id=chosen)[:2])
        if not found:
            raise InvalidMetricCombinationError(
                "The selected simulation evaluation is not available in this workspace."
            )
        if len(found) > 1:
            raise InvalidMetricCombinationError(
                "The selected evaluation maps to multiple simulation outputs."
            )
        return str(found[0].id), found[0]

    def _eval_metric(
        self,
        metric: Mapping[str, Any],
        source: _Relation,
        bucket: str,
        label: str | None,
        bind: Bind,
    ) -> Statement:
        from simulate.services.run_results_v3_scoring import (
            UNMEASURED_EVAL_STATUSES,
            resolve_eval_scoring_spec,
        )

        key, config = self._eval_binding(metric)
        spec = None
        if config is not None and getattr(config, "eval_template", None) is not None:
            spec = resolve_eval_scoring_spec(config)
        score, passed, failed = _eval_cell_sql(spec)
        output_type = metric.get("output_type", "SCORE")
        aggregation = self._aggregation(metric)
        if aggregation == "count":
            aggregate = "count()"
        elif output_type == "PASS_FAIL":
            judged = f"nullIf(countIf({passed} OR {failed}), 0)"
            aggregate = {
                "pass_rate": f"countIf({passed}) * 100.0 / {judged}",
                "fail_rate": f"countIf({failed}) * 100.0 / {judged}",
                "pass_count": f"countIf({passed})",
                "fail_count": f"countIf({failed})",
            }[aggregation]
        elif output_type in ("CHOICE", "CHOICES"):
            aggregate = f"length(groupUniqArrayArray({_CHOICE_LABELS_SQL}))"
        else:
            aggregate = aggregate_sql(aggregation, score)

        shown = [f"{bucket} AS created_bucket"]
        if label:
            shown.append(f"{label} AS label")
        entry = f"JSONExtractRaw(c.eval_outputs, {bind.text(key)})"
        _, body = source.render()
        rows = _Relation(
            f"(SELECT *, JSONExtractRaw(entry, 'output') AS out FROM (SELECT "
            f"{', '.join(shown)}, {entry} AS entry {body}) AS stored) AS results"
        )
        rows.outer.append("ifNull(entry, '') != ''")
        status = _folded(_json_text("entry", "status"))
        rows.outer.append(f"{status} NOT IN {_sql_texts(UNMEASURED_EVAL_STATUSES)}")
        return DashboardQueryBuilder._bucketed(
            self,
            rows,
            "created_bucket",
            "label" if label else None,
            aggregate,
            bind,
            period=False,
        )

    def _breakdown_sql(self) -> str | None:
        if not self.breakdowns:
            return None
        item = self.breakdowns[0]
        if item.get("source") and item["source"] != "simulation":
            return None
        if item.get("type", "system_metric") != "system_metric":
            raise InvalidMetricCombinationError(
                "Simulation breakdowns do not support this property type."
            )
        name = item.get("name", "")
        if name not in SIMULATION_BREAKDOWN_COLUMNS:
            raise InvalidMetricCombinationError(
                f"Unsupported simulation breakdown dimension: {name}"
            )
        return SIMULATION_BREAKDOWN_COLUMNS[name]

    @staticmethod
    def _filter(
        filters: Iterable[Mapping[str, Any]], source: _Relation, bind: Bind
    ) -> None:
        for item in filters:
            if item.get("source") and item["source"] != "simulation":
                continue
            if item.get("metric_type", "") != "system_metric":
                raise InvalidMetricCombinationError(
                    "Simulation filters do not support this property type."
                )
            name = item.get("metric_name", "")
            if name not in SIMULATION_FILTER_COLUMNS:
                raise InvalidMetricCombinationError(
                    f"Unsupported simulation filter dimension: {name}"
                )
            operator, value = str(item.get("operator") or ""), item.get("value")
            if operator not in _PRESENCE_OPERATORS and _is_blank(value):
                continue
            column = SIMULATION_FILTER_COLUMNS[name]
            if name in _SIMULATION_TEXTS:
                source.outer.append(text_predicate(bind, column, operator, value))
            else:
                source.outer.append(
                    number_predicate(bind, column, operator, value, name)
                )


# -- the values a filter offers ----------------------------------------------------------------------

END_USER_VALUE_COLUMNS = frozenset({"user_id", "user_id_type", "user_id_hash"})


def _listed_values(
    bind: Bind, value: str, body: str, search: str, limit: int
) -> Statement:
    """``val``: the distinct non-empty ``value`` of ``body`` that hold ``search``,
    by any case. Asks for ``limit`` rows; a full reply may be cut off."""
    found = f"SELECT {value} AS val {body}"
    matches = ["ifNull(val, '') != ''"]
    if search:
        matches.append(f"position(lowerUTF8(val), {bind.text(search.lower())}) > 0")
    rows = bind.named("result_rows", int(limit), "UInt64")
    return (
        f"SELECT val FROM ({found}) AS listed WHERE {' AND '.join(matches)} "
        f"GROUP BY val ORDER BY val LIMIT {rows}",
        bind.params,
    )


def end_user_values_query(
    project_ids: Sequence[str], column: str, *, search: str = "", limit: int = 500
) -> Statement:
    """What the end users of the projects have in ``column``."""
    if column not in END_USER_VALUE_COLUMNS or not project_ids:
        raise ValueError("end user values need a known column and their projects")
    bind = Bind()
    projects = bind.named("project_ids", [str(p) for p in project_ids], "Array(String)")
    body = f"FROM curated_end_users WHERE project_id IN {projects}"
    return _listed_values(bind, column, body, search, limit)


def used_eval_configs_query(
    config_ids: Sequence[str], since: datetime | None = None
) -> Statement:
    """``config_id``: which of the eval configs have a result, since ``since``.
    The table has no project, so take the ids from the project's own configs."""
    bind = Bind()
    listed = bind.named("config_ids", [str(c) for c in config_ids], "Array(String)")
    window = ""
    if since is not None:
        start = bind.named("start_ns", to_ns(since), "Int64")
        window = f" AND {created_ns_sql()} >= {start}"
    return (
        "SELECT custom_eval_config_id AS config_id FROM pg_tracer_eval_logger "
        f"WHERE {_ROW_LIVE} AND custom_eval_config_id IN {listed}{window} "
        "GROUP BY config_id ORDER BY config_id",
        bind.params,
    )


def cell_status_values_query(
    workspace_id: str, *, search: str = "", limit: int = 500
) -> Statement:
    """The statuses of the cells in the workspace's datasets."""
    if not workspace_id:
        raise ValueError("cell statuses need their workspace")
    bind = Bind()
    workspace = bind.named("workspace_id", str(workspace_id))
    live = f"{_ROW_LIVE} AND {_NO_TOMBSTONE}"
    ctes, arms = DatasetQueryBuilder._live_cell_ctes_and_arms(
        live_ds=(
            f"SELECT id FROM pg_model_hub_dataset WHERE {live} "
            f"AND workspace_id = {workspace}"
        ),
        live_cols=(
            f"SELECT id, dataset_id FROM pg_model_hub_column WHERE {live} "
            "AND dataset_id IN (SELECT id FROM live_ds)"
        ),
        live_rows=(
            f"SELECT id, dataset_id FROM pg_model_hub_row WHERE {live} "
            "AND id != '' AND dataset_id IN (SELECT id FROM live_ds)"
        ),
        group_cols=("dataset_id", "column_id", "status"),
    )
    body = (
        f"FROM ({arms}) AS c INNER JOIN live_cols AS k "
        "ON k.id = c.column_id AND k.dataset_id = c.dataset_id"
    )
    sql, params = _listed_values(bind, "c.status", body, search, limit)
    return f"{ctes}{sql}", params


def simulation_values_query(
    workspace_id: str, name: str, *, search: str = "", limit: int = 500
) -> Statement:
    """The values of dimension ``name`` on all simulated calls of the workspace."""
    if name not in SIMULATION_FILTER_COLUMNS:
        raise ValueError(f"unknown simulation dimension: {name}")
    builder = SimulationQueryBuilder({"workspace_id": workspace_id})
    bind = Bind()
    # Every call there is: the epoch to the end of what nanoseconds can hold.
    source = _Relation(
        builder._calls(
            bind, datetime(1970, 1, 1, tzinfo=UTC), datetime(2262, 1, 1, tzinfo=UTC)
        )
    )
    value = f"toString({SIMULATION_FILTER_COLUMNS[name]})"
    return _listed_values(bind, value, source.render()[1], search, limit)


# -- monitors --------------------------------------------------------------------------------------

# Measured by ``count()``: a window without spans is 0, not "no data".
ZERO_ON_EMPTY_VALUE_METRICS = frozenset({"count_of_errors"})
_TOKEN_METRICS = frozenset(
    {"token_usage", "daily_tokens_spent", "monthly_tokens_spent"}
)
# A window that spent nothing is "no data", so a low-spend alert does not fire.
NULL_ON_NO_SPEND_METRICS = _TOKEN_METRICS | {"daily_cost"}
_SUMMED_METRICS = ZERO_ON_EMPTY_VALUE_METRICS | NULL_ON_NO_SPEND_METRICS
_MONITOR_EVAL_LOOKBACK_NS = DAY_NS

_MONITOR_NUMBER_COLUMNS = {
    "latency": "duration_ms",
    "latency_ms": "duration_ms",
    "avg_latency_ms": "duration_ms",
    "cost": "cost_usd",
    "avg_cost": "cost_usd",
    "tokens": "total_tokens",
    "total_tokens": "total_tokens",
    "input_tokens": "input_tokens",
    "prompt_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "completion_tokens": "output_tokens",
}
_MONITOR_TEXT_COLUMNS = {
    "id": "span_id",
    "span_id": "span_id",
    "trace_id": "trace_id",
    "name": "ifNull(name, '')",
    "span_name": "ifNull(name, '')",
    "model": "ifNull(model, '')",
    "provider": "ifNull(provider, '')",
    "status": "ifNull(status, '')",
    "service_name": "ifNull(attributes['service_name'], '')",
    "observation_type": "ifNull(attributes['observation_type'], '')",
    "span_kind": "ifNull(attributes['observation_type'], '')",
    "node_type": "ifNull(attributes['observation_type'], '')",
    "session_id": "ifNull(session_id, '')",
    "trace_session_id": "ifNull(session_id, '')",
}


class MonitorMetricsQueryBuilder:
    """The statements of one monitor: its value in a window (``value``), the mean
    and deviation of its past (``mean``, ``stddev``), and its series
    (``timestamp``, ``value``).

    A span counts by when it started, not by when it arrived, and a window holds
    its start and not its end. ``filters`` are the monitor's own; one that cannot
    be applied raises ``ValueError``, since a check that ignored it would alert
    on other spans than the monitor names.
    """

    def __init__(
        self,
        project_id: str,
        filters: Mapping[str, Any] | None = None,
        eval_config_id: str | None = None,
        eval_output_type: str | None = None,
        threshold_metric_value: str | None = None,
        provider_error_free: bool = False,
    ) -> None:
        if not project_id:
            raise ValueError("a monitor needs its project")
        self.project_id = str(project_id)
        self.eval_config_id = eval_config_id
        self.eval_output_type = eval_output_type
        self.threshold_metric_value = threshold_metric_value
        self.provider_error_free = provider_error_free
        self.raw_filters = dict(filters or {})
        # Refuses a filter when the monitor is built, not when it first runs.
        self._conditions(Bind())

    # -- the spans a monitor watches -------------------------------------------------------

    def _conditions(self, bind: Bind) -> list[str]:
        conditions: list[str] = []
        for key, value in self.raw_filters.items():
            if key == "observation_type":
                if not isinstance(value, (str, list)):
                    raise ValueError(
                        f"Invalid value for observation_type filter: {value!r}"
                    )
                kinds = value if isinstance(value, list) else [value]
                held = "ifNull(attributes['observation_type'], '')"
                conditions.append(
                    f"{held} IN {bind.texts(kinds)}" if kinds else "1 = 0"
                )
            elif key == "span_attributes_filters" and value:
                conditions += [self._condition(item, bind) for item in value]
            elif key not in ("project_id", "span_attributes_filters"):
                # Not a filter on spans. Refusing it would stop a monitor that
                # has always run with it.
                logger.info("monitor_filter_key_ignored", key=key)
        return conditions

    @staticmethod
    def _condition(item: Mapping[str, Any], bind: Bind) -> str:
        config = item.get("filter_config") or item.get("filterConfig") or {}
        kind = str(config.get("col_type") or config.get("colType") or "SPAN_ATTRIBUTE")
        if kind == "SPAN_ATTRIBUTE":
            return span_attribute_predicate(bind, item)
        name = str(item.get("column_id") or item.get("columnId") or "")
        operator = str(config.get("filter_op") or config.get("filterOp") or "equals")
        value = config.get("filter_value", config.get("filterValue"))
        internal = {"contains": "str_contains", "not_contains": "str_not_contains"}.get(
            operator, _OPERATOR_ALIASES.get(operator, operator)
        )
        if kind in ("SYSTEM_METRIC", "NORMAL"):
            if name in _MONITOR_NUMBER_COLUMNS:
                column = _MONITOR_NUMBER_COLUMNS[name]
                return number_predicate(bind, column, internal, value, name)
            if name in _MONITOR_TEXT_COLUMNS:
                return text_predicate(
                    bind, _MONITOR_TEXT_COLUMNS[name], internal, value
                )
        raise ValueError(f"Unsupported monitor filter: {name or kind}")

    def _spans(self, bind: Bind, start: datetime, end: datetime, *extra: str) -> str:
        conditions = [
            f"project_id = {bind.named('project_id', self.project_id)}",
            "is_deleted = 0",
            f"start_ns >= {bind.named('start_ns', to_ns(start), 'Int64')}",
            f"start_ns < {bind.named('end_ns', to_ns(end), 'Int64')}",
            *extra,
            *self._conditions(bind),
        ]
        return f"FROM spans WHERE {' AND '.join(conditions)}"

    def _sessions(self, spans: str, bucket: str = "") -> str:
        """Per session the spans in error; a merged session counts as one."""
        key = f"{bucket} AS bucket, " if bucket else ""
        group = "bucket, " if bucket else ""
        return (
            f"(SELECT {group}if(ifNull(moved.survivor, '') = '', seen.sid, moved.survivor) "
            "AS session, sum(seen.errors) AS errors FROM "
            f"(SELECT {key}session_id AS sid, countIf(status = 'ERROR') AS errors {spans} "
            f"AND ifNull(session_id, '') NOT IN ('', '{NIL_UUID}') GROUP BY {group}sid) AS seen "
            "LEFT JOIN (SELECT old_id, max(new_id) AS survivor FROM trace_session_id_remap "
            "GROUP BY old_id) AS moved ON moved.old_id = seen.sid "
            f"GROUP BY {group}session) AS sessions"
        )

    @staticmethod
    def _providers(spans: str, bucket: str = "") -> str:
        key = f"{bucket} AS bucket, " if bucket else ""
        group = "bucket, " if bucket else ""
        return (
            f"(SELECT {key}provider, countIf(status = 'ERROR') AS errors {spans} "
            f"AND ifNull(provider, '') != '' GROUP BY {group}provider) AS providers"
        )

    # -- evals ------------------------------------------------------------------------------

    def _eval_value(self, bind: Bind) -> str | None:
        """An eval result as the number the monitor averages, NULL for none."""
        if not self.eval_config_id:
            return None
        if self.eval_output_type == "SCORE":
            return "output_float"
        if self.eval_output_type == "PASS_FAIL":
            wanted = "true" if self.threshold_metric_value == "Passed" else "false"
            return (
                f"if(output_bool IS NULL, NULL, if(output_bool = {wanted}, 1.0, 0.0))"
            )
        if self.eval_output_type == "CHOICES" and self.threshold_metric_value:
            choice = bind.text(self.threshold_metric_value)
            chosen = (
                "arrayExists(x -> JSONExtract(x, 'String') = "
                f"{choice}, ifNull(JSONExtractArrayRaw(output_str_list), []))"
            )
            return f"if({chosen}, 1.0, 0.0)"
        return None

    def _eval_rows(
        self, bind: Bind, start: datetime, end: datetime, bucket: str = ""
    ) -> str:
        """The completed results of the eval on what the monitor watches, as
        ``output_*`` and, with ``bucket``, the bucket of the activity.

        A result on a span counts when that span is in the window, whenever the
        eval ran. A result on a session counts when the session has such a span:
        once, or once per bucket the session was active in.
        """
        spans = self._spans(bind, start, end)
        config = bind.named("eval_config_id", str(self.eval_config_id))
        since = bind.named(
            "eval_start_ns", to_ns(start) - _MONITOR_EVAL_LOOKBACK_NS, "Int64"
        )
        created = created_ns_sql()
        results = (
            "SELECT ifNull(observation_span_id, '') AS span, "
            "ifNull(trace_session_id, '') AS session, "
            f"ifNull(target_type, 'span') AS target, {created} AS created_ns, "
            "output_float, output_bool, output_str_list FROM pg_tracer_eval_logger "
            f"WHERE custom_eval_config_id = {config} AND {_ROW_LIVE} "
            "AND NOT ifNull(error, false) AND ifNull(output_str, '') != 'ERROR' "
            "AND ifNull(status, '') NOT IN ('pending', 'running', 'skipped', 'errored') "
            f"AND {created} >= {since}"
        )
        values = "e.output_float AS output_float, e.output_bool AS output_bool, "
        values += "e.output_str_list AS output_str_list"
        shown, key, group, late = "", "", "", ""
        if bucket:
            shown, key, group = (
                ", w.bucket AS bucket",
                f", {bucket} AS bucket",
                ", bucket",
            )
            late = f" WHERE e.created_ns >= w.bucket - {_MONITOR_EVAL_LOOKBACK_NS}"
        survivor = (
            "SELECT old_id, max(new_id) AS survivor FROM trace_session_id_remap "
            "GROUP BY old_id"
        )

        def resolved(source: str, column: str, extra: str = "") -> str:
            """``source`` with ``column`` replaced by the session it became."""
            return (
                f"(SELECT if(ifNull(m.survivor, '') = '', q.{column}, m.survivor) AS sid"
                f"{extra} FROM ({source}) AS q LEFT JOIN ({survivor}) AS m "
                f"ON m.old_id = q.{column})"
            )

        members = resolved(
            f"SELECT session_id AS session{key} {spans} AND ifNull(session_id, '') != '' "
            f"GROUP BY session{group}",
            "session",
            ", q.bucket AS bucket" if bucket else "",
        )
        scored = resolved(
            f"SELECT * FROM ({results}) AS r WHERE target = 'session' AND session != ''",
            "session",
            ", q.created_ns AS created_ns, q.output_float AS output_float, "
            "q.output_bool AS output_bool, q.output_str_list AS output_str_list",
        )
        return (
            f"(SELECT {values}{shown} FROM ({results}) AS e INNER JOIN "
            f"(SELECT span_id AS k, min(start_ns) AS first_ns{', min(' + bucket + ') AS bucket' if bucket else ''} "
            f"{spans} GROUP BY k) AS w ON w.k = e.span WHERE e.span != '' "
            f"UNION ALL SELECT {values}{shown} FROM {scored} AS e INNER JOIN "
            f"(SELECT sid{group} FROM {members} AS every GROUP BY sid{group}) AS w "
            f"ON w.sid = e.sid{late}) AS results"
        )

    # -- the statements -----------------------------------------------------------------------

    @staticmethod
    def _span_measure(metric_type: str) -> tuple[str, tuple[str, ...]] | None:
        """The value of one span for a metric that averages spans, and which
        spans it is about."""
        failed = "if(status = 'ERROR', 1.0, 0.0)"
        return {
            "error_rates_for_function_calling": (failed, ("kind = 'TOOL'",)),
            "llm_api_failure_rates": (failed, ("kind = 'LLM'",)),
            "span_response_time": ("duration_ms", ()),
            "llm_response_time": ("duration_ms", ("kind = 'LLM'",)),
        }.get(metric_type)

    @staticmethod
    def _total(metric_type: str, *, null_without_spend: bool) -> str | None:
        """The aggregate of a metric that counts or adds up its spans."""
        if metric_type in ZERO_ON_EMPTY_VALUE_METRICS:
            return "countIf(status = 'ERROR')"
        if metric_type in _TOKEN_METRICS:
            return (
                "nullIf(sum(total_tokens), 0)"
                if null_without_spend
                else "sum(total_tokens)"
            )
        if metric_type == "daily_cost":
            if null_without_spend:
                return "if(countIf(cost_usd != 0) = 0, NULL, sum(cost_usd))"
            return "sum(cost_usd)"
        return None

    def _share(self, metric_type: str) -> str | None:
        """Which sessions or providers a share metric counts."""
        if metric_type == "error_free_session_rates":
            return "errors = 0"
        if metric_type == "service_provider_error_rates":
            return "errors = 0" if self.provider_error_free else "errors > 0"
        return None

    def _group(self, metric_type: str, spans: str, bucket: str = "") -> str:
        if metric_type == "error_free_session_rates":
            return self._sessions(spans, bucket)
        return self._providers(spans, bucket)

    def build_metric_value_query(
        self, metric_type: str, start_time: datetime, end_time: datetime
    ) -> Statement:
        """One row with ``value``, NULL when the window has no data."""
        metric_type, bind = str(metric_type), Bind()
        if metric_type == "evaluation_metrics":
            value = self._eval_value(bind)
            if value is None:
                return "SELECT NULL AS value", {}
            rows = self._eval_rows(bind, start_time, end_time)
            return f"SELECT avg({value}) AS value FROM {rows}", bind.params
        total = self._total(metric_type, null_without_spend=True)
        if total:
            spans = self._spans(bind, start_time, end_time)
            return f"SELECT {total} AS value {spans}", bind.params
        measure = self._span_measure(metric_type)
        if measure:
            value, about = measure
            spans = self._spans(bind, start_time, end_time, *about)
            return f"SELECT avg({value}) AS value {spans}", bind.params
        counted = self._share(metric_type)
        if counted:
            groups = self._group(metric_type, self._spans(bind, start_time, end_time))
            return (
                f"SELECT countIf({counted}) / nullIf(count(), 0) AS value FROM {groups}",
                bind.params,
            )
        return "SELECT NULL AS value", {}

    def build_historical_stats_query(
        self,
        metric_type: str,
        start_time: datetime,
        end_time: datetime,
        interval_kind: str | None = None,
        bucket_seconds: int | None = None,
    ) -> Statement:
        """One row with the ``mean`` and ``stddev`` a value is compared with.

        A rate or a latency is taken over its spans. A count or a sum is taken
        over periods: whole windows of ``bucket_seconds`` counted back from the
        end, at least one even when the range is shorter, or calendar periods of
        ``interval_kind``. A period without spans is not one of them.
        """
        metric_type, bind = str(metric_type), Bind()
        nothing = "SELECT NULL AS mean, NULL AS stddev", {}
        population = "SELECT avg({v}) AS mean, stddevPop({v}) AS stddev "
        if metric_type == "evaluation_metrics":
            value = self._eval_value(bind)
            if value is None:
                return nothing
            rows = self._eval_rows(bind, start_time, end_time)
            return population.format(v=value) + f"FROM {rows}", bind.params
        measure = self._span_measure(metric_type)
        if measure:
            value, about = measure
            spans = self._spans(bind, start_time, end_time, *about)
            return population.format(v=value) + spans, bind.params
        counted = self._share(metric_type)
        if counted:
            groups = self._group(metric_type, self._spans(bind, start_time, end_time))
            value = f"if({counted}, 1.0, 0.0)"
            return population.format(v=value) + f"FROM {groups}", bind.params
        total = self._total(metric_type, null_without_spend=True)
        if not total:
            return nothing
        if bucket_seconds:
            seconds = int(bucket_seconds)
            end_time = parse_datetime(end_time).replace(microsecond=0)
            covered = int((end_time - parse_datetime(start_time)).total_seconds())
            windows = max(1, covered // seconds)
            start_time = end_time - timedelta(seconds=windows * seconds)
            last = bind.named("last_ns", to_ns(end_time) - 1, "Int64")
            bucket = f"intDiv({last} - start_ns, {seconds * 1_000_000_000})"
        else:
            bucket = bucket_sql(
                interval_kind or "hour",
                "start_ns",
                parse_datetime(start_time),
                parse_datetime(end_time),
            )
        spans = self._spans(bind, start_time, end_time)
        return (
            "SELECT ifNull(avg(total), 0) AS mean, ifNull(stddevSamp(total), 0) AS stddev "
            f"FROM (SELECT {bucket} AS bucket, {total} AS total {spans} GROUP BY bucket) "
            "AS periods",
            bind.params,
        )

    def build_time_series_query(
        self,
        metric_type: str,
        start_time: datetime,
        end_time: datetime,
        frequency_seconds: int,
        *,
        null_on_no_spend: bool = False,
    ) -> Statement:
        """``timestamp`` and ``value`` per period of ``frequency_seconds``, whole
        since the epoch. With ``null_on_no_spend`` a period that spent nothing is
        NULL, as in the value query, and else 0."""
        metric_type, bind = str(metric_type), Bind()
        nothing = "SELECT NULL AS timestamp, NULL AS value FROM spans WHERE 1 = 0", {}
        step = int(frequency_seconds) * 1_000_000_000
        bucket = f"intDiv(start_ns, {step}) * {step}"
        tail = "GROUP BY timestamp ORDER BY timestamp"
        if metric_type == "evaluation_metrics":
            value = self._eval_value(bind)
            if value is None:
                return nothing
            rows = self._eval_rows(bind, start_time, end_time, bucket)
            return (
                f"SELECT bucket AS timestamp, avg({value}) AS value FROM {rows} {tail}",
                bind.params,
            )
        total = self._total(metric_type, null_without_spend=null_on_no_spend)
        measure = self._span_measure(metric_type)
        if total or measure:
            value, about = (total, ()) if total else (f"avg({measure[0]})", measure[1])
            spans = self._spans(bind, start_time, end_time, *about)
            return (
                f"SELECT {bucket} AS timestamp, {value} AS value {spans} {tail}",
                bind.params,
            )
        counted = self._share(metric_type)
        if not counted:
            return nothing
        spans = self._spans(bind, start_time, end_time)
        groups = self._group(metric_type, spans, bucket)
        return (
            f"SELECT bucket AS timestamp, countIf({counted}) / count() AS value "
            f"FROM {groups} {tail}",
            bind.params,
        )


# -- the charts of a project ------------------------------------------------------------

# How far around a result's window a trace may have started and still be the
# trace that was scored.
_CHART_TRACE_MARGIN = timedelta(days=1)
_USAGE_FACTS = (
    "cost",
    "tokens",
    "prompt",
    "completion",
    "known",
    "known_cost",
    "unknown",
)
_NO_VALUE_METRICS = ("time_to_first_token", "agent_talk_percentage")


def cost_coverage(subtotal: float, known: int, unknown: int) -> Row:
    """How much of a cost is known. It says nothing about the read itself."""
    status = "complete"
    if unknown:
        status = "partial" if known else "unknown"
    return {
        "status": status,
        "known_subtotal": float(subtotal),
        "known_fact_count": int(known),
        "unknown_fact_count": int(unknown),
    }


class ObserveChartReader:
    """The series of a project's charts under the filters of its lists.

    A system metric counts the spans the span list shows for the same filters.
    An eval chart counts results by when they were made, and with a filter only
    those on a trace the trace list shows for it.

    A filter that cannot be applied raises ``UnsupportedFilterShapeError``.
    """

    # What the list beside the charts is of. A subclass that draws all spans of
    # the traces its ``_scored_traces`` selects says ``trace``.
    grain = "span"

    def __init__(
        self,
        project_id: str,
        filters: Sequence[Mapping[str, Any]],
        interval: str,
        *,
        annotation_label_ids: Iterable[Any] | None = None,
        service: TrajectDbQueryService | None = None,
        deadline: ReadDeadline | None = None,
    ) -> None:
        # Here and not above: these modules load the skill and voice readers,
        # which a dashboard never needs.
        from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder

        if not project_id:
            raise ValueError("a chart needs its project")
        self.project_id = str(project_id)
        self.filters = [dict(item) for item in filters or ()]
        self.labels = annotation_label_ids
        self.service = service
        self.deadline = deadline
        window = BaseQueryBuilder.analyze_bounded_datetime_filters(
            self.filters, strict=True
        )
        self.start, self.end, self.empty = window.start, window.end, window.empty
        self.exclusions = window.exclusions
        self.narrowing = [
            item
            for item in self.filters
            if not BaseQueryBuilder.is_datetime_filter(item)
        ]
        self.interval = long_window_interval(
            str(interval).lower(), self.start, self.end
        )
        # An empty window still draws the one bucket it is in.
        last = max(self.end, self.start + timedelta(microseconds=1))
        self.buckets = generate_time_buckets(self.start, last, self.interval)

    def _rows(self, statement: Statement) -> list[Row]:
        sql, params = statement
        return read_rows(sql, params, service=self.service, deadline=self.deadline)

    def _eval_config_ids(self) -> list[str] | None:
        """The project's evals. Only a ``has_eval`` filter asks for them; the
        lists' builders take it for false when they are not given."""
        named = {item.get("column_id") or item.get("columnId") for item in self.filters}
        if "has_eval" not in named:
            return None
        from tracer.services.trajectdb.query_builders import (
            session_user_view_helpers as pages,
        )

        return pages.eval_config_lookup([self.project_id])("")[0]

    @staticmethod
    def _metadata(started: float, queries: int, rows: int) -> Row:
        return {
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
            "query_exact": True,
            "query_provenance": "exact_snapshot",
            "query_count": queries,
            "query_rows_returned": rows,
            "query_elapsed_ms": round((monotonic() - started) * 1000, 3),
        }

    def _points(
        self, values: Mapping[str, Any], *keys: str, fill: Any = 0
    ) -> list[Row]:
        """One point per bucket, with its value under each of ``keys``."""
        points = []
        for bucket in self.buckets:
            value = values.get(bucket)
            if isinstance(value, float):
                value = round(value, 9) if math.isfinite(value) else None
            shown = fill if value is None else value
            points.append({"timestamp": bucket, **dict.fromkeys(keys, shown)})
        return points

    # -- system metrics -------------------------------------------------------------------
    #
    # Reading an attribute of every span takes ten times as long as reading its
    # columns, and a test on one in WHERE is cheap again. So the first statement
    # reads columns only, as if no span were marked, and the others read just the
    # marked spans, for what they change.

    def _chosen_spans(
        self, only: str = "1 = 1", flags: str = ""
    ) -> tuple[str, str, dict[str, Any]]:
        """``(relation, tests, params)``: the spans of the window that pass the
        filters and ``only``, and what is still to be tested on its rows."""
        from tracer.services.trajectdb.query_builders.trace_view_helpers import (
            SpanViewListBuilder,
        )

        spans = SpanViewListBuilder(
            self.project_id,
            filters=self.filters,
            annotation_label_ids=self.labels,
            eval_config_ids=self._eval_config_ids(),
        )
        _, again = spans.compiled()
        arms = spans.row_arms()
        params = {
            **spans.params,
            "project_id": self.project_id,
            "chart_start_ns": to_ns(self.start),
            "chart_end_ns": to_ns(self.end),
        }
        held = {leaf.alias: leaf.value for leaf in again}
        relation = self._read_arms(only, arms, flags, held)
        return relation, " AND ".join(leaf.exact for leaf in again) or "1 = 1", params

    def _read_arms(
        self, only: str, arms: Sequence[str], flags: str, held: Mapping[str, str] | None = None
    ) -> str:
        """``_read_plain`` of the window's spans that meet ``only`` and one of
        ``arms`` (``_ViewListBuilder.row_arms``)."""
        reads = [
            self._read_plain(" AND ".join(filter(None, [self._WINDOW, only, arm])), flags, held)
            for arm in arms
        ]
        if len(reads) == 1:
            return reads[0]
        return " UNION ALL ".join(
            f"SELECT * FROM ({read}) AS text_arm_{n}" for n, read in enumerate(reads)
        )

    def _read_plain(
        self, where: str, flags: str = "", held: Mapping[str, str] | None = None
    ) -> str:
        """The spans of ``where`` with their bucket, the columns the charts use,
        ``flags`` and ``held`` (a name and its expression over ``spans``).

        The columns and attributes are read as they are stored, and the bucket and
        the flags are computed outside: next to ``FROM spans`` a function reads
        every span whole."""
        columns = (
            "trace_id, span_id, name, kind, status, duration_ms, cost_usd, "
            "total_tokens, input_tokens, output_tokens"
        )
        names: dict[str, str] = {}
        flags = self._HELD_ATTRIBUTE.sub(
            lambda found: names.setdefault(found[0], f"held_{len(names)}"), flags
        )
        read = "".join(f", {sql} AS {name}" for sql, name in names.items())
        read += "".join(f", {sql} AS {name}" for name, sql in (held or {}).items())
        return (
            f"SELECT {bucket_sql(self.interval, 'start_ns', self.start, self.end)} "
            f"AS time_bucket, {columns}{flags}{''.join(f', {name}' for name in held or ())} "
            f"FROM (SELECT start_ns, {columns}{read} FROM spans WHERE {where}) AS plain"
        )

    def _apart(self, params: dict[str, Any]) -> list[str]:
        """The tests that leave out what a time filter cuts out of the window."""
        tests = []
        for number, (first, last) in enumerate(self.exclusions):
            params[f"apart_from_{number}"] = to_ns(first)
            params[f"apart_to_{number}"] = to_ns(last)
            tests.append(
                f"(start_ns < {{apart_from_{number}:Int64}} "
                f"OR start_ns >= {{apart_to_{number}:Int64}})"
            )
        return tests

    _HELD_ATTRIBUTE: Final = re.compile(r"attributes\['[^']+'\]")

    def _is_simulation_exclusion_only(self) -> bool:
        """Whether ``narrowing`` is solely ``TRACE_SIMULATION_EXCLUSION_FILTER``
        on a trace-grain chart (the default Observe Traces chart)."""
        if self.grain != "trace" or getattr(self, "context", "trace") != "trace":
            return False
        if len(self.narrowing) != 1:
            return False
        item = self.narrowing[0]
        if item.get("_eval_task_trace_root") is not True:
            return False
        column = item.get("column_id") or item.get("columnId")
        if column != "simulation_marked":
            return False
        config = item.get("filter_config") or item.get("filterConfig") or {}
        op = str(config.get("filter_op") or config.get("filterOp") or "equals").strip().lower()
        if op not in ("equals", "is"):
            return False
        raw = config.get("filter_value", config.get("filterValue"))
        return raw is False

    def _excluded_sim_ctes(
        self, params: dict[str, Any], *, only_where: str | None = None
    ) -> tuple[str, str]:
        """CTEs + ``trace_id NOT IN (...)`` predicate equivalent to
        ``TRACE_SIMULATION_EXCLUSION_FILTER`` on a trace chart: excludes
        simulated traces (any span with a canonical mark from ``start - 8d``)
        and traces with no root span in ``[start - 1d, end + 1d)``.

        Avoids ``GROUP BY trace_id, day`` + multi-million-row ``SEMI LEFT JOIN``s
        by running the outer chart query directly on Path 4.7 with
        ``VecPred::CoreTraceIdIn { negated: true }``.
        """
        from tracer.services.simulation_visibility import marked_row_sql
        from tracer.services.trajectdb.query_builders.trace_view_helpers import (
            CHILD_START_FLOOR,
        )

        first = self.start - _CHART_TRACE_MARGIN
        last = self.end + _CHART_TRACE_MARGIN
        params.update(
            project_id=self.project_id,
            excl_near_ns=to_ns(first - CHILD_START_FLOOR),
            excl_trace_start_ns=to_ns(first),
            excl_trace_end_ns=to_ns(last),
        )
        near_scope = (
            "project_id = {project_id:String} AND is_deleted = 0 "
            "AND start_ns >= {excl_near_ns:Int64}"
        )
        trace_scope = (
            "project_id = {project_id:String} AND is_deleted = 0 "
            "AND start_ns >= {excl_trace_start_ns:Int64} "
            "AND start_ns < {excl_trace_end_ns:Int64}"
        )
        ctes: list[str] = []
        only_guard = ""
        if only_where:
            ctes.append(
                f"sim_only_gate AS (SELECT count() AS n FROM spans WHERE {only_where})"
            )
            only_guard = " AND (SELECT n FROM sim_only_gate) > 0"
        ctes.extend(
            [
                "sim_traces AS ("
                f"SELECT trace_id AS t FROM spans WHERE {near_scope} "
                f"AND {marked_row_sql()}{only_guard} GROUP BY t)",
                "sim_unmarked AS ("
                f"SELECT countIf({ROOT_MARK_SQL} IS NULL) AS n FROM spans "
                f"WHERE {trace_scope}{only_guard})",
                "sim_rooted_mixed AS ("
                f"SELECT trace_id AS t FROM spans WHERE {trace_scope} "
                f"AND {ROOT_MARK_SQL} = '1' "
                f"AND (SELECT n FROM sim_unmarked) > 0{only_guard} GROUP BY t "
                "UNION ALL "
                f"SELECT trace_id AS t FROM spans WHERE {trace_scope} "
                f"AND {ROOT_MARK_SQL} IS NULL AND parent_span_id IS NULL "
                f"AND (SELECT n FROM sim_unmarked) > 0{only_guard} GROUP BY t)",
                "sim_rootless AS ("
                "SELECT t FROM ("
                f"SELECT trace_id AS t, countIf({ROOT_MARK_SQL} = '1') AS r "
                f"FROM spans WHERE {trace_scope} "
                f"AND (SELECT n FROM sim_unmarked) = 0{only_guard} GROUP BY t"
                ") AS rc WHERE r = 0 "
                "UNION ALL "
                f"SELECT trace_id AS t FROM spans WHERE {trace_scope} "
                f"AND (SELECT n FROM sim_unmarked) > 0{only_guard} "
                "AND trace_id NOT IN (SELECT t FROM sim_rooted_mixed) GROUP BY t)",
                "sim_excluded AS ("
                "SELECT t FROM sim_traces UNION ALL SELECT t FROM sim_rootless)",
            ]
        )
        return ", ".join(ctes), "trace_id NOT IN (SELECT t FROM sim_excluded)"

    def _drawn_spans_with_ctes(
        self, only: str, flags: str
    ) -> tuple[str, str, str, dict[str, Any]]:
        """Like ``_drawn_spans``, returning an optional leading CTE list for
        the pure simulation-exclusion fast path. Uses a hash ``LEFT ANTI JOIN``
        against ``sim_excluded`` (never ungrouped ``trace_id NOT IN (...)``,
        which scans the excluded set linearly per row)."""
        if self._is_simulation_exclusion_only():
            params: dict[str, Any] = {
                "project_id": self.project_id,
                "chart_start_ns": to_ns(self.start),
                "chart_end_ns": to_ns(self.end),
            }
            base_where = [self._WINDOW, only, *self._apart(params)]
            ctes, _ = self._excluded_sim_ctes(
                params, only_where=" AND ".join(base_where)
            )
            held: dict[str, str] = {}
            rewritten = self._HELD_ATTRIBUTE.sub(
                lambda found: held.setdefault(found[0], f"held_{len(held)}"), flags
            )
            shown = (
                "trace_id span_id name kind status duration_ms cost_usd total_tokens "
                "input_tokens output_tokens"
            ).split()
            kept = [*shown, "start_ns"]
            read = ", ".join(
                [*kept, *(f"{sql} AS {name}" for sql, name in held.items())]
            )
            passed = ", ".join(
                f"every_span.{name} AS {name}" for name in [*kept, *held.values()]
            )
            relation = (
                f"SELECT {bucket_sql(self.interval, 'start_ns', self.start, self.end)} "
                f"AS time_bucket, {', '.join(shown)}{rewritten} FROM ("
                f"SELECT {passed} FROM (SELECT {read} FROM spans "
                f"WHERE {' AND '.join(base_where)}) AS every_span "
                "LEFT ANTI JOIN (SELECT t AS excl_trace FROM sim_excluded "
                "GROUP BY excl_trace) AS excl "
                "ON excl.excl_trace = every_span.trace_id) AS of_traces"
            )
            return ctes, relation, "1 = 1", params
        relation, tests, params = self._drawn_spans(only, flags)
        return "", relation, tests, params

    def _drawn_spans(
        self, only: str, flags: str
    ) -> tuple[str, str, dict[str, Any]]:
        """``_chosen_spans``, with the chosen traces joined when it is all spans
        of some traces that are drawn. ``trace_id IN (...)`` there takes over 25 s
        for 100,000 spans, and a computed column in the joined read 4 s."""
        if self.grain != "trace" or not self.narrowing:
            return self._chosen_spans(only, flags)
        params: dict[str, Any] = {
            "project_id": self.project_id,
            "chart_start_ns": to_ns(self.start),
            "chart_end_ns": to_ns(self.end),
        }
        where = [self._WINDOW, only, *self._apart(params)]
        held: dict[str, str] = {}
        flags = self._HELD_ATTRIBUTE.sub(
            lambda found: held.setdefault(found[0], f"held_{len(held)}"), flags
        )
        shown = (
            "trace_id span_id name kind status duration_ms cost_usd total_tokens "
            "input_tokens output_tokens"
        ).split()
        kept = [*shown, "start_ns"]
        read = ", ".join(
            [
                *kept,
                *(f"{sql} AS {name}" for sql, name in held.items()),
            ]
        )
        passed = ", ".join(f"every_span.{name} AS {name}" for name in [*kept, *held.values()])
        return (
            f"SELECT {bucket_sql(self.interval, 'start_ns', self.start, self.end)} "
            f"AS time_bucket, {', '.join(shown)}{flags} FROM ("
            f"SELECT {passed} FROM (SELECT {read} FROM spans WHERE {' AND '.join(where)}) "
            "AS every_span SEMI LEFT JOIN (SELECT trace_id AS drawn_trace FROM "
            f"({self._scored_traces(params)}) AS listed_traces GROUP BY drawn_trace) "
            "AS drawn ON drawn.drawn_trace = every_span.trace_id) AS of_traces",
            "1 = 1",
            params,
        )

    _WINDOW: Final = (
        "project_id = {project_id:String} AND is_deleted = 0 "
        "AND start_ns >= {chart_start_ns:Int64} AND start_ns < {chart_end_ns:Int64}"
    )
    _USED: Final = "(total_tokens > 0 OR input_tokens > 0 OR output_tokens > 0)"
    _BILLED: Final = f"({_USED} OR kind = 'LLM' OR cost_usd != 0)"
    _REPEATS: Final = "attributes['fi.usage.contribution'] = 'none'"
    _TURN: Final = "attributes['fi.usage.scope'] = 'turn'"
    _PRICED: Final = "attributes['fi.cost.kind'] IN ('provider_reported', 'estimated')"
    _UNPRICED: Final = "attributes['fi.cost.kind'] = 'unknown'"
    # What can repeat the usage of the spans it wraps.
    _WRAPPER: Final = (
        "(kind != 'LLM' AND (name = {summary_name:String} "
        "OR attributes['gen_ai.operation.name'] = 'invoke_agent'))"
    )
    _FLAGS: Final = (
        f", ifNull({_REPEATS}, false) AS repeats_usage, ifNull({_TURN}, false) AS is_turn, "
        f"ifNull({_PRICED}, false) AS is_priced, ifNull({_UNPRICED}, false) AS is_unpriced, "
        "attributes['gen_ai.usage.total_tokens'] AS reported_tokens"
    )
    # A total sent without its input and output is stored as 0 and left in the
    # attribute (``span_reader.REPORTED_TOKENS_SUM``).
    _REPORTED: Final = (
        "(total_tokens = 0 AND attributes['gen_ai.usage.total_tokens'] > 0)"
    )

    @classmethod
    def _plain_usage(cls) -> dict[str, str]:
        """The usage of spans that carry no mark: all of it counts, and every
        cost is known."""
        return {
            "cost": "sum(ifNull(cost_usd, 0))",
            "tokens": "sum(ifNull(total_tokens, 0))",
            "prompt": "sum(ifNull(input_tokens, 0))",
            "completion": "sum(ifNull(output_tokens, 0))",
            "known": f"countIf({cls._BILLED})",
            "known_cost": "sum(ifNull(cost_usd, 0))",
            "unknown": "toInt64(0)",
        }

    @classmethod
    def _marked_usage(cls) -> dict[str, str]:
        """The usage of spans by their marks (``_FLAGS``): one that says it
        repeats another's has none, and a cost can be unknown."""
        counted = "NOT repeats_usage"
        unknown = f"(is_unpriced AND ({cls._USED} OR kind = 'LLM' OR is_turn))"
        known = (
            f"{counted} AND NOT {unknown} AND ({cls._BILLED} OR is_turn OR is_priced)"
        )
        return {
            "cost": f"sumIf(ifNull(cost_usd, 0), {counted})",
            "tokens": (
                f"(sumIf(ifNull(total_tokens, 0), {counted}) + ifNull("
                f"sumIf(reported_tokens, {counted} AND total_tokens = 0), 0))"
            ),
            "prompt": f"sumIf(ifNull(input_tokens, 0), {counted})",
            "completion": f"sumIf(ifNull(output_tokens, 0), {counted})",
            "known": f"countIf({known})",
            "known_cost": f"sumIf(ifNull(cost_usd, 0), {known})",
            "unknown": f"countIf({counted} AND {unknown})",
        }

    _FAILED: Final = "status IN ('ERROR', 'ERRORED', 'FAILED')"

    def _summed_query(self, of_traces: bool) -> Statement:
        """``system_metrics_query`` of all spans, or of all spans of the chosen
        traces: summed by trace and time before anything is joined."""
        params: dict[str, Any] = {
            "project_id": self.project_id,
            "chart_start_ns": to_ns(self.start),
            "chart_end_ns": to_ns(self.end),
        }
        where_parts = [self._WINDOW, *self._apart(params)]
        prefix = ""
        if of_traces and self._is_simulation_exclusion_only():
            ctes, keep = self._excluded_sim_ctes(params)
            prefix = f"WITH {ctes} "
            where_parts.append(keep)
            of_traces = False
        where = " AND ".join(where_parts)
        facts = {
            "n": "count()",
            "took": "sum(duration_ms)",
            "timed": "count(duration_ms)",
            "failed": f"countIf({self._FAILED})",
            "cost_sum": "sum(cost_usd)",
            "token_sum": "sum(total_tokens)",
            "prompt_sum": "sum(input_tokens)",
            "completion_sum": "sum(output_tokens)",
            "billed": f"countIf({self._BILLED})",
        }
        trace = "trace_id AS t, " if of_traces else ""
        summed = (
            f"SELECT {trace}{coarse_start_sql(self.interval)} AS b, "
            f"{', '.join(f'{sql} AS {name}' for name, sql in facts.items())} "
            f"FROM spans WHERE {where} GROUP BY {'t, ' if of_traces else ''}b"
        )
        chosen = (
            f"SEMI LEFT JOIN (SELECT trace_id AS drawn FROM ({self._scored_traces(params)}) "
            "AS listed_traces GROUP BY drawn) AS kept ON kept.drawn = summed.t "
            if of_traces
            else ""
        )

        def total(name: str) -> str:
            summed = f"ifNull(sum(summed.{name}), 0)"
            return summed if name == "cost_sum" else f"toInt64({summed})"

        return (
            f"{prefix}SELECT {bucket_sql(self.interval, 'summed.b', self.start, self.end)} "
            f"AS time_bucket, sum(summed.n) AS spans, "
            "sum(summed.took) / nullIf(sum(summed.timed), 0) AS latency, "
            f"sum(summed.failed) AS failures, {total('cost_sum')} AS cost, "
            f"{total('token_sum')} AS tokens, {total('prompt_sum')} AS prompt, "
            f"{total('completion_sum')} AS completion, sum(summed.billed) AS known, "
            f"{total('cost_sum')} AS known_cost, toInt64(0) AS unknown "
            f"FROM ({summed}) AS summed {chosen}"
            "GROUP BY time_bucket ORDER BY time_bucket",
            params,
        )

    def system_metrics_query(self) -> Statement:
        """Per bucket the spans, their latency and errors, and their usage as if
        none of them were marked."""
        if self.grain != "voice" and not self.narrowing:
            return self._summed_query(of_traces=False)
        if self.grain == "trace":
            return self._summed_query(of_traces=True)
        relation, tests, params = self._chosen_spans()
        usage = ", ".join(
            f"{sql} AS {fact}" for fact, sql in self._plain_usage().items()
        )
        return (
            "SELECT time_bucket, count() AS spans, avg(duration_ms) AS latency, "
            "countIf(upper(status) IN ('ERROR', 'ERRORED', 'FAILED')) AS failures, "
            f"{usage} FROM ({relation}) AS chosen WHERE {tests} "
            "GROUP BY time_bucket ORDER BY time_bucket",
            params,
        )

    def marked_usage_query(self) -> Statement:
        """Per bucket what the marks of its spans change in that usage, and how
        many ``wrappers`` there are to look into."""
        from tracer.services.trajectdb.query_builders.why_decompose import SUMMARY_NAME

        def none(column: str) -> str:
            return f"({column} IS NULL OR {column} = 0)"

        unused = " AND ".join(
            none(c)
            for c in ("total_tokens", "input_tokens", "output_tokens", "cost_usd")
        )
        marked = (
            f"({self._REPEATS} OR {self._UNPRICED} OR {self._WRAPPER} OR {self._REPORTED} "
            f"OR ({unused} AND kind != 'LLM' AND ({self._TURN} OR {self._PRICED})))"
        )
        flags = f"{self._FLAGS}, ifNull({self._WRAPPER}, false) AS is_wrapper"
        ctes, relation, tests, params = self._drawn_spans_with_ctes(marked, flags)
        params["summary_name"] = SUMMARY_NAME
        plain = self._plain_usage()
        changes = ", ".join(
            f"{sql} - {plain[fact]} AS {fact}"
            for fact, sql in self._marked_usage().items()
        )
        prefix = f"WITH {ctes} " if ctes else ""
        return (
            f"{prefix}SELECT time_bucket, {changes}, "
            f"countIf(is_wrapper AND NOT repeats_usage AND ({self._USED} OR cost_usd != 0)) "
            f"AS wrappers FROM ({relation}) AS chosen WHERE {tests} "
            "GROUP BY time_bucket ORDER BY time_bucket",
            params,
        )

    def repeated_usage_query(self) -> Statement:
        """Per bucket the usage of the wrappers that repeat that of the spans they
        wrap."""
        from tracer.services.trajectdb.query_builders.user_usage import repeating_ctes
        from tracer.services.trajectdb.query_builders.why_decompose import SUMMARY_NAME

        scope = (
            "project_id = {project_id:String} AND is_deleted = 0 "
            "AND start_ns >= {chart_start_ns:Int64} AND start_ns < {proof_end_ns:Int64}"
        )
        ctes, relation, tests, params = self._drawn_spans_with_ctes(
            self._WRAPPER, self._FLAGS
        )
        params["summary_name"] = SUMMARY_NAME
        # What a wrapper wraps can start after the window ends.
        params["proof_end_ns"] = to_ns(self.end + _CHART_TRACE_MARGIN)
        usage = ", ".join(
            f"{sql} AS {fact}" for fact, sql in self._marked_usage().items()
        )
        all_ctes = f"{ctes}, {repeating_ctes(scope)}" if ctes else repeating_ctes(scope)
        return (
            f"WITH {all_ctes} "
            f"SELECT time_bucket, {usage} FROM (SELECT * FROM ({relation}) "
            f"AS chosen WHERE {tests}) AS wrapping INNER JOIN repeating "
            "ON repeating.repeat_trace = wrapping.trace_id "
            "AND repeating.repeat_span = wrapping.span_id "
            "GROUP BY time_bucket ORDER BY time_bucket",
            params,
        )

    def system_metrics(self) -> Row:
        """Every system metric's series, by its name."""
        started, queries = monotonic(), 0
        rows: list[Row] = []
        found: dict[str, Row] = {}

        def change(changes: Iterable[Row], sign: int) -> None:
            for changed in changes:
                row = found.get(changed["time_bucket"].isoformat())
                if row is None:
                    continue  # its first span arrived after the first statement
                for fact in _USAGE_FACTS:
                    row[fact] += sign * (changed[fact] or 0)

        if not self.empty:
            rows, queries = self._rows(self.system_metrics_query()), 1
            found = {row["time_bucket"].isoformat(): row for row in rows}
        if rows:
            marked = self._rows(self.marked_usage_query())
            change(marked, 1)
            queries += 1
            if any(row["wrappers"] for row in marked):
                change(self._rows(self.repeated_usage_query()), -1)
                queries += 1

        def series(value: Any, *keys: str) -> list[Row]:
            return self._points({b: value(row) for b, row in found.items()}, *keys)

        tokens = series(lambda row: row["tokens"], "value", "tokens")
        prompt = series(lambda row: row["prompt"], "value")
        completion = series(lambda row: row["completion"], "value")
        cost = series(lambda row: row["cost"] / row["spans"], "value", "cost")
        for point in cost:
            row = found.get(point["timestamp"], {})
            point["cost_coverage"] = cost_coverage(
                round(max(row.get("known_cost", 0), 0), 9),
                row.get("known", 0),
                row.get("unknown", 0),
            )
        return {
            "latency": series(lambda row: row["latency"], "value", "latency"),
            "tokens": tokens,
            "cost": cost,
            "traffic": series(lambda row: row["spans"], "traffic"),
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "input_tokens": prompt,
            "output_tokens": completion,
            "total_tokens": tokens,
            "error_rate": series(
                lambda row: row["failures"] * 100.0 / row["spans"], "value"
            ),
            # The bundle has never computed these two; their charts do.
            **{
                name: self._points({}, "value", fill=None) for name in _NO_VALUE_METRICS
            },
            **self._metadata(started, queries, len(rows)),
        }

    # -- evals ----------------------------------------------------------------------------

    def _scored_traces(self, params: dict[str, Any]) -> str:
        """The traces that pass the filters and started near the window."""
        from tracer.services.trajectdb.query_builders.trace_view_helpers import (
            TraceViewListBuilder,
        )

        first, last = self.start - _CHART_TRACE_MARGIN, self.end + _CHART_TRACE_MARGIN
        near = {
            "column_id": "start_time",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [first.isoformat(), last.isoformat()],
            },
        }
        traces = TraceViewListBuilder(
            self.project_id,
            filters=[*self.narrowing, near],
            annotation_label_ids=self.labels,
            eval_config_ids=self._eval_config_ids(),
        )
        _, again = traces.compiled()
        params.update(traces.params)
        params.update(
            project_id=self.project_id,
            trace_start_ns=to_ns(first),
            trace_end_ns=to_ns(last),
        )
        where = [
            "project_id = {project_id:String} AND is_deleted = 0",
            "start_ns >= {trace_start_ns:Int64} AND start_ns < {trace_end_ns:Int64}",
        ]
        # A test of the root's row and one of its trace are each quick to read,
        # and together they read every span whole.
        scope, parts = " AND ".join(where), traces._parts
        rows = " AND ".join([scope, *(f"({part})" for part in parts.of_row)])
        columns = ", ".join(
            ["trace_id", *(f"{leaf.value} AS {leaf.alias}" for leaf in again)]
        )
        roots = union_sql(columns, [f"{rows} AND {arm}" for arm in root_arms(scope)])
        relation = f"SELECT trace_id FROM ({roots}) AS roots"
        if again:
            relation += f" WHERE {' AND '.join(leaf.exact for leaf in again)}"
        if parts.members:
            joins, plain = [], []
            for number, member in enumerate(parts.members):
                if (
                    hasattr(member, "relation")
                    and hasattr(member, "negate")
                    and getattr(member, "columns", "") == "trace_id"
                ):
                    kind = "LEFT ANTI" if member.negate else "SEMI LEFT"
                    joins.append(
                        f"{kind} JOIN (SELECT trace_id AS member_{number} "
                        f"FROM ({member.relation}) AS set_{number} "
                        f"GROUP BY member_{number}) AS kept_{number} "
                        f"ON kept_{number}.member_{number} = passing.trace_id"
                    )
                else:
                    plain.append(member)
            if "0 = 1" in plain:
                return f"SELECT trace_id FROM ({relation}) AS passing WHERE 0 = 1"
            if plain:
                members = " AND ".join(f"({part})" for part in plain)
                joins.append(
                    f"SEMI LEFT JOIN (SELECT trace_id AS member FROM spans "
                    f"WHERE {scope} AND {members} GROUP BY member) AS listed "
                    "ON listed.member = passing.trace_id"
                )
            relation = (
                f"SELECT passing.trace_id AS trace_id FROM ({relation}) AS passing "
                + " ".join(joins)
            )
        return relation

    def eval_query(
        self, eval_config_id: str, output_type: str, choices: Sequence[str] = ()
    ) -> Statement:
        """Per bucket ``results`` and ``value``, or for a choice eval
        ``answered`` and ``chosen_<n>``. The table has no project: the caller
        must have found the config in this project."""
        params: dict[str, Any] = {}
        bind = Bind(params)
        traces = ""
        if self.narrowing:
            traces = f" AND trace_id IN ({self._scored_traces(params)})"
        config = bind.named("chart_eval_config_id", str(eval_config_id))
        low = bind.named("chart_start_ns", to_ns(self.start), "Int64")
        high = bind.named("chart_end_ns", to_ns(self.end), "Int64")
        when = [f"created_ns >= {low}", f"created_ns < {high}"]
        for number, (first, last) in enumerate(self.exclusions):
            begins = bind.named(f"left_out_from_{number}", to_ns(first), "Int64")
            ends = bind.named(f"left_out_to_{number}", to_ns(last), "Int64")
            when.append(f"(created_ns < {begins} OR created_ns >= {ends})")
        done = (
            "(NOT ifNull(error, false) AND ifNull(output_str, '') != 'ERROR' "
            "AND ifNull(status, '') NOT IN ('pending', 'running', 'skipped', 'errored'))"
        )
        if output_type == "PASS_FAIL":
            values = (
                "avgIf(if(output_bool = true, 100.0, 0.0), "
                f"output_bool IS NOT NULL AND {done}) AS value"
            )
        elif output_type == "CHOICES" and choices:
            names = bind.named(
                "chart_choices", [str(c) for c in choices], "Array(String)"
            )
            answered = (
                f"{done} AND (notEmpty(labels) OR ifNull(output_str, '') IN {names})"
            )
            values = f"countIf({answered}) AS answered" + "".join(
                f", countIf({answered} AND (arrayExists(x -> x = {choice}, labels) "
                f"OR ifNull(output_str, '') = {choice})) AS chosen_{number}"
                for number, choice in enumerate(
                    bind.named(f"chart_choice_{n}", str(c))
                    for n, c in enumerate(choices)
                )
            )
        else:
            values = "avg(output_float) * 100 AS value"
        labels = (
            "arrayMap(x -> ifNull(JSONExtract(x, 'String'), ''), "
            "ifNull(JSONExtractArrayRaw(output_str_list), []))"
        )
        return (
            f"SELECT {bucket_sql(self.interval, 'created_ns', self.start, self.end)} "
            f"AS time_bucket, count() AS results, {values} FROM ("
            f"SELECT {created_ns_sql()} AS created_ns, output_float, output_bool, "
            f"output_str, {labels} AS labels, status, error FROM pg_tracer_eval_logger "
            f"WHERE custom_eval_config_id = {config} AND {_ROW_LIVE}{traces}"
            f") AS made WHERE {' AND '.join(when)} "
            "GROUP BY time_bucket ORDER BY time_bucket",
            params,
        )

    def eval_series(
        self,
        eval_config_id: str,
        name: str,
        output_type: str,
        choices: Sequence[str] = (),
    ) -> list[Row]:
        """The series of an eval: its mean score or pass rate, in percent, or
        for a choice eval one series per choice. A bucket without an answer has
        no rate; a score chart draws it as 0."""
        from tracer.services.trajectdb.query_builders.eval_metrics import (
            normalize_eval_output_type,
        )

        started = monotonic()
        kind = normalize_eval_output_type(output_type)
        choices = [str(choice) for choice in choices] if kind == "CHOICES" else []
        rows: list[Row] = []
        if not self.empty:
            rows = self._rows(self.eval_query(eval_config_id, kind, choices))
        found = {row["time_bucket"].isoformat(): row for row in rows}
        shared = {
            "id": str(eval_config_id),
            "metric_name": str(eval_config_id),
            **self._metadata(started, 0 if self.empty else 1, len(rows)),
        }

        def points(values: Mapping[str, Any]) -> list[Row]:
            fill = 0 if kind == "SCORE" else None
            return [
                {
                    **point,
                    "primary_traffic": found.get(point["timestamp"], {}).get(
                        "results", 0
                    ),
                }
                for point in self._points(values, "value", fill=fill)
            ]

        if kind == "CHOICES":
            return [
                {
                    "name": f"{name} - {choice}",
                    "data": points(
                        {
                            bucket: row[f"chosen_{number}"] * 100.0 / row["answered"]
                            for bucket, row in found.items()
                            if row["answered"]
                        }
                    ),
                    **shared,
                }
                for number, choice in enumerate(choices)
            ]
        values = {bucket: row["value"] for bucket, row in found.items()}
        return [{"name": name, "data": points(values), **shared}]


# -- the spans offered to a dataset import ------------------------------------------------


class SourceSpanSelection:
    """The spans a dataset import can take from a project: its spans, or, for
    ``traces`` and ``sessions``, its root spans (with a session).

    ``ids`` limits it to those listed under ``trace_id``, ``span_id`` or
    ``trace_session_id``. The window starts at ``since`` and ends before
    ``until``, or at it when ``until_included``.
    """

    _COUNTED: Final = {
        "traces": "uniqExact(trace_id)",
        "sessions": "uniqExact(trace_session_id)",
        "spans": "count()",
    }

    def __init__(
        self,
        project_id: str,
        organization_id: str,
        kind: str,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        until_included: bool = False,
        ids: Mapping[str, Sequence[Any]] | None = None,
    ) -> None:
        if not project_id or not organization_id or kind not in self._COUNTED:
            raise ValueError("a source selection needs its project and its kind")
        self.kind = kind
        self.bind = Bind()
        self.owned = (
            f"project_id = {self.bind.named('project_id', str(project_id))} "
            f"AND attributes['org_id'] = {self.bind.named('org_id', str(organization_id))} "
            "AND is_deleted = 0"
        )
        self.where = [self.owned]
        if since is not None:
            start = self.bind.named("since_ns", to_ns(since), "Int64")
            self.where.append(f"start_ns >= {start}")
        if until is not None:
            end = self.bind.named("until_ns", to_ns(until), "Int64")
            self.where.append(f"start_ns {'<=' if until_included else '<'} {end}")
        if kind != "spans":
            self.where.append("parent_span_id IS NULL")
        if kind == "sessions":
            self.where.append(self._in_a_session())
        for column, wanted in (ids or {}).items():
            if column not in ("trace_id", "span_id", "trace_session_id"):
                raise ValueError(f"unknown source id {column!r}")
            self.where.append(f"{column} IN {self.bind.texts(wanted)}")

    @staticmethod
    def _in_a_session() -> str:
        return f"ifNull(trace_session_id, '') NOT IN ('', '{NIL_UUID}')"

    def only_failing(self, traces: Iterable[str], sessions: Iterable[str]) -> bool:
        """Limit it to what holds one of these. ``False`` when there are none:
        then nothing is selected."""
        traces, sessions = sorted(traces), sorted(sessions)
        failing = []
        if traces and self.kind == "sessions":
            # A session that holds a failing trace is a failing session: all of
            # its roots count, not only the failing trace's own.
            failing.append(
                f"trace_session_id IN (SELECT trace_session_id FROM spans WHERE {self.owned} "
                f"AND {self._in_a_session()} AND trace_id IN {self.bind.texts(traces)})"
            )
        elif traces:
            failing.append(f"trace_id IN {self.bind.texts(traces)}")
        if sessions:
            failing.append(f"trace_session_id IN {self.bind.texts(sessions)}")
        if failing:
            self.where.append(f"({' OR '.join(failing)})")
        return bool(failing)

    def rows_query(self, limit: int) -> Statement:
        """``span_id``, ``trace_id``, ``session_id``, ``name`` and ``timestamp``
        of the newest ``limit``."""
        rows = self.bind.named("result_rows", int(limit), "UInt64")
        return (
            "SELECT span_id, trace_id, trace_session_id AS session_id, name, "
            f"start_ns AS timestamp FROM spans WHERE {' AND '.join(self.where)} "
            f"ORDER BY start_ns DESC, span_id LIMIT {rows}",
            self.bind.params,
        )

    def count_query(self) -> Statement:
        """``matching``: how many traces, sessions or spans there are."""
        return (
            f"SELECT {self._COUNTED[self.kind]} AS matching FROM spans "
            f"WHERE {' AND '.join(self.where)}",
            self.bind.params,
        )


__all__ = [
    "AGGREGATIONS",
    "CALENDAR_PRESETS",
    "DATASET_BREAKDOWN_COLUMNS",
    "DATASET_DIMENSION_SOURCES",
    "DATASET_FILTER_COLUMNS",
    "DATASET_METRIC_UNITS",
    "DISTRIBUTION_QUERY_MODE",
    "GRANULARITIES",
    "METRIC_UNITS",
    "NULL_ON_NO_SPEND_METRICS",
    "SIMULATION_BREAKDOWN_COLUMNS",
    "SIMULATION_FILTER_COLUMNS",
    "SIMULATION_METRIC_UNITS",
    "SIMULATION_STRING_DIMENSIONS",
    "ZERO_ON_EMPTY_VALUE_METRICS",
    "Bind",
    "DashboardQueryBuilder",
    "DatasetQueryBuilder",
    "InvalidMetricCombinationError",
    "MonitorMetricsQueryBuilder",
    "ObserveChartReader",
    "SimulationQueryBuilder",
    "SourceSpanSelection",
    "WidgetQueryBuilder",
    "bucket_sql",
    "calendar_preset_day",
    "cell_status_values_query",
    "dataset_metric_filter_applies",
    "end_user_values_query",
    "generate_time_buckets",
    "long_window_interval",
    "rank_and_cap_series",
    "rank_series",
    "read_rows",
    "resolve_calendar_preset",
    "resolve_time_range",
    "simulation_values_query",
    "span_attribute_predicate",
    "used_eval_configs_query",
]
