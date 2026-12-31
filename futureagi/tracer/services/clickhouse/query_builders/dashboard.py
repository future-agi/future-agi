"""
Dashboard Query Builder for ClickHouse.

Translates a widget ``query_config`` dict into one or more ClickHouse SQL
queries.  Unlike the other builders this class does NOT extend
:class:`BaseQueryBuilder` because it operates on multiple project IDs and
produces multiple queries (one per metric).

Supports four metric types:
- **system_metric** -- columns on the ``spans`` table (latency, tokens, cost, etc.)
- **eval_metric** -- aggregates from ``tracer_eval_logger FINAL``
- **annotation_metric** -- aggregates from ``model_hub_score FINAL``
- **custom_attribute** -- ``span_attr_num`` / ``span_attr_str`` map columns on ``spans``
"""

import json
import logging
import math
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID
from zoneinfo import ZoneInfo

from django.conf import settings

from tfc.constants.api_calls import FIX_CHECK_RUN_EVAL_SOURCE
from tracer.constants.dashboard import (
    DASHBOARD_NUMERIC_ONLY_AGGREGATIONS,
    annotation_breakdown_error,
    text_annotation_aggregation_error,
)
from tracer.services.clickhouse.eval_expressions import (
    EVAL_FALSY_OUTPUTS,
    EVAL_NUMERIC_OUTPUT_PATTERN,
    EVAL_TRUTHY_OUTPUTS,
    eval_has_structured_score,
    eval_output_presence_expr,
    sql_str_set,
)
from tracer.services.clickhouse.eval_logger_table import (
    eval_logger_live_state_columns,
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.query_builders.base import (
    exact_datetime_bounds_in_sql,
    filtered_window_statement,
)
from tracer.services.clickhouse.query_builders.expressions import (
    annotation_numeric_value_expr,
    nullable_score_project_expr,
    period_aggregate_group_by,
    period_aggregate_select,
    prompt_version_label_expr,
)
from tracer.services.clickhouse.query_builders.filters import (
    BooleanMetaFilterShapeError,
    ClickHouseFilterBuilder,
    boolean_meta_presence_condition,
    build_null_test_predicate,
    resolve_annotation_label_output_type,
    resolve_boolean_meta_value,
    resolve_eval_filter_metadata,
    thumbs_vote_sql_expr,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    _validate_attribute_key,
    compile_span_attribute_row_predicate,
)
from tracer.services.clickhouse.query_builders.ttft import TTFT_FILTER_EXPRESSION
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.trace_project_scope import (
    latest_live_project_traces_sql,
)
from tracer.services.clickhouse.v2.id_remap_sql import (
    NIL_UUID,
    bounded_survivor_map_subquery,
    resolved_id_expr,
)
from tracer.services.clickhouse.v2.query_builders.env_release_sql import (
    ENVIRONMENT_READ_SQL,
    RELEASE_READ_SQL,
)
from tracer.services.clickhouse.value_recording_gate import (
    UrlValueVerdicts,
    decide_url_values,
    link_placeholders,
    link_values_may_need_a_verdict,
    value_holds_a_url,
)

if TYPE_CHECKING:
    from tracer.services.clickhouse.query_service import QueryExecutor
    from tracer.services.simulation_recordings import EvidenceExecute

logger = logging.getLogger(__name__)

DASHBOARD_QUERY_METADATA_FIELDS = (
    "query_complete",
    "query_status",
    "query_sampled",
    "query_error_code",
    "query_sampling_strategy",
    "query_sampling_interval_seconds",
    "query_sample_limit",
    "query_sample_per_bucket",
    "breakdown_values_omitted",
)

# How long one request looks up the recording verdicts of its URL labels; the
# snapshot worker goes on for longer (``gate_breakdown_results``).
_BREAKDOWN_LOOKUP_REQUEST_WALL_MS = 10_000
_NO_URL_VERDICTS = UrlValueVerdicts(frozenset(), frozenset(), frozenset())


@dataclass(frozen=True, slots=True)
class _BreakdownLabel:
    """A breakdown label some parts of which hold a link that is not shown."""

    # Each part of the label, and whether it is shown as it is.
    parts: tuple[tuple[str, bool], ...]
    prefix: str = ""
    # A skill-agent label is a JSON list, which ``format_results`` reads.
    as_json: bool = False

    def hidden(self) -> list[str]:
        return [text for text, shown in self.parts if not shown]

    def render(self, placeholders: Mapping[str, str]) -> str:
        texts = [text if shown else placeholders[text] for text, shown in self.parts]
        return json.dumps(texts) if self.as_json else self.prefix + " / ".join(texts)


# Allowed characters for ClickHouse map keys: alphanumeric, dots, underscores, hyphens
_SAFE_ATTR_KEY_RE = re.compile(r"^[a-zA-Z0-9._\-]+$")

# ClickHouse excludes MATERIALIZED columns from ``alias.*`` unless the
# session-level ``asterisk_include_materialized_columns`` setting is enabled.
# Eval queries consume four materialized fields after the physical-latest
# subquery, so keep the projection explicit and independent of session
# settings.  Limit this to columns used by the dashboard query rather than
# coupling the read to every physical column in the CDC table.
_USAGE_EVAL_LATEST_COLUMNS = (
    "id",
    "organization_id",
    "workspace_id",
    "status",
    "eval_score",
    "eval_output_str",
    "eval_trace_id",
    "eval_dataset_id",
    "source",
    "source_id",
    "deleted",
    "created_at",
    "_peerdb_is_deleted",
    "_peerdb_version",
)
_USAGE_EVAL_STORAGE_KEY = "organization_id, source_id, created_at, id"


def _usage_eval_project_expr() -> str:
    from model_hub.selectors.eval_usage import _SOURCE_PROJECT_EXPR

    return f"toUUIDOrZero({_SOURCE_PROJECT_EXPR})"


def _usage_eval_latest_projection(
    alias: str, *, include_config: bool = False, presence_type: str | None = None
) -> str:
    columns = _USAGE_EVAL_LATEST_COLUMNS + (("config",) if include_config else ())
    expressions = [f"{alias}.{column}" for column in columns]
    expressions.append(f"{_usage_eval_project_expr()} AS eval_project_id")
    if presence_type:
        # The materialized score defaults to zero. Carry only the typed
        # presence bit with the same winning row, never the full config.
        present = eval_output_presence_expr(
            f"JSONExtractString({alias}.config), 'output', 'output'", presence_type
        )
        expressions.append(f"toUInt8({present}) AS eval_output_present")
    return ",\n                        ".join(expressions)


def _usage_eval_scope(scope_column: str, alias: str) -> str:
    return f"{alias}.{scope_column} = toUUID(%({scope_column})s)"


def _usage_eval_request_slice(scope_column: str, alias: str) -> str:
    return f"""
        FROM usage_apicalllog AS {alias}
        PREWHERE {_usage_eval_scope(scope_column, alias)}
          AND {alias}.source_id = %(eval_template_id)s
          AND {alias}.created_at >= %(start_date)s
          AND {alias}.created_at < %(end_date)s
    """


def _visible_trace_keys(candidate_trace_ids: str | None = None) -> str:
    """Live project/trace keys; a missing stamp matches only a sole owner."""
    candidates = (
        f"AND trace_project_scan.id IN ({candidate_trace_ids})"
        if candidate_trace_ids
        else ""
    )
    return f"""
        SELECT
            if(GROUPING(trace_project_scan.project_id) = 1,
               toUUID('{NIL_UUID}'), trace_project_scan.project_id) AS recorded_project_id,
            trace_project_scan.id AS trace_id,
            argMax(trace_project_scan.project_id, trace_project_scan._version) AS owner_project_id,
            toUInt8(1) AS matched
        FROM traces AS trace_project_scan
        PREWHERE trace_project_scan.project_id IN %(project_ids)s {candidates}
        GROUP BY GROUPING SETS (
            (trace_project_scan.project_id, trace_project_scan.id),
            (trace_project_scan.id)
        )
        HAVING argMax(trace_project_scan.is_deleted, trace_project_scan._version) = 0
           AND (GROUPING(trace_project_scan.project_id) = 0
                OR uniqExact(trace_project_scan.project_id) = 1)
    """


def _sanitize_attr_key(key: str) -> str:
    """Validate an attribute key is safe for use in ClickHouse map access expressions."""
    if not key or not _SAFE_ATTR_KEY_RE.match(key):
        raise ValueError(f"Invalid attribute key: {key!r}")
    return key


# ---------------------------------------------------------------------------
# Metric resolution tables
# ---------------------------------------------------------------------------

_AGENT_TALK_PERCENTAGE_ROOT_EXPR = (
    ClickHouseFilterBuilder.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS[
        "agent_talk_percentage"
    ]
)

# Derived numeric metrics that use NULL, not the empty string, for "no value".
_NULL_ABSENT_METRICS = frozenset({"agent_talk_percentage", "time_to_first_token"})

SYSTEM_METRICS: dict[str, tuple[str, str]] = {
    "project": ("spans", "project_id"),
    "latency": ("spans", "latency_ms"),
    "error_rate": ("spans", "CASE WHEN status='ERROR' THEN 1.0 ELSE 0.0 END"),
    "tokens": ("spans", "total_tokens"),
    "input_tokens": ("spans", "prompt_tokens"),
    "output_tokens": ("spans", "completion_tokens"),
    # Preserve the native catalog identities alongside the dashboard names.
    "prompt_tokens": ("spans", "prompt_tokens"),
    "completion_tokens": ("spans", "completion_tokens"),
    "total_tokens": ("spans", "total_tokens"),
    "agent_talk_percentage": (
        "spans",
        # Keep shared canonical root/ratio math; exclude non-finite results.
        f"if(isFinite({_AGENT_TALK_PERCENTAGE_ROOT_EXPR}), "
        f"{_AGENT_TALK_PERCENTAGE_ROOT_EXPR}, null)",
    ),
    # NULL when the span carries no TTFT; seconds-unit spans read in ms.
    "time_to_first_token": ("spans", TTFT_FILTER_EXPRESSION),
    "cost": ("spans", "cost"),
    "session_count": (
        "spans",
        "nullIf(trace_session_id, toUUID('00000000-0000-0000-0000-000000000000'))",
    ),
    "user_count": (
        "spans",
        # dictGetOrDefault cannot take NULL keys; keep both branches as String.
        "if(end_user_id IS NULL "
        "OR end_user_id = toUUID('00000000-0000-0000-0000-000000000000'), "
        "NULL, "
        "dictGetOrDefault("
        "'end_users_dict', 'user_id', "
        "assumeNotNull(end_user_id), "
        "toString(assumeNotNull(end_user_id))))",
    ),
    "trace_count": ("spans", "trace_id"),
    "span_count": ("spans", "id"),
    # String dimensions (for breakdown/filter)
    "model": ("spans", "model"),
    "status": ("spans", "status"),
    "service_name": ("spans", "service_name"),
    "span_kind": ("spans", "observation_type"),
    "provider": ("spans", "provider"),
    "environment": ("spans", ENVIRONMENT_READ_SQL),
    "release": ("spans", RELEASE_READ_SQL),
    "session": ("spans", "trace_session_id"),
    "user": ("spans", "end_user_id"),
    "user_id_type": ("spans", "end_user_id"),  # resolved via dict in column map
    # Prompt dimensions
    "prompt_name": ("spans", "prompt_version_id"),
    "prompt_version": ("spans", "prompt_version_id"),
    "prompt_label": ("spans", "prompt_label_id"),
    # Tags
    "tag": ("spans", "tags"),
}

# These are cataloged SYSTEM_METRIC *filters*, but they are not physical
# columns on ``spans`` and therefore must not be added to ``SYSTEM_METRICS``.
# Treating them as ordinary system metrics either dropped the predicate on
# legacy widgets or rejected the current registry-bound payload.  They are
# trace relations whose boolean value is compiled below as exact membership or
# anti-membership over the authoritative eval/annotation stores.
PRESENCE_SYSTEM_METRIC_FILTERS = frozenset({"has_eval", "has_annotation"})

# Eval-row dimensions answered from ``usage_apicalllog`` itself, not from spans.
EVAL_SOURCE_DIMENSIONS = frozenset({"source", "eval_source"})
EVAL_DATASET_DIMENSION = "dataset"

# Dashboard widgets carry their own operator vocabulary
# (``DASHBOARD_FILTER_OP_TO_INTERNAL`` in ``tracer/views/dashboard.py``). Map it
# onto the list vocabulary the shared boolean meta-filter parser speaks.
_PRESENCE_FILTER_OP_ALIAS = {
    "equal_to": "equals",
    "not_equal_to": "not_equals",
    "is_set": "is_not_null",
    "is_not_set": "is_null",
}

_TAGS_FILTER_OP_ALIAS = {
    "str_contains": "contains",
    "str_not_contains": "not_contains",
    "equal_to": "contains",
    "not_equal_to": "not_contains",
    "equals": "contains",
    "not_equals": "not_contains",
    "in": "contains",
    "not_in": "not_contains",
    "is_set": "is_not_null",
    "is_not_set": "is_null",
}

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
    "session_count": "",
    "user_count": "",
    "trace_count": "",
    "span_count": "",
    "model": "",
    "status": "",
    "service_name": "",
    "span_kind": "",
    "provider": "",
    "environment": "",
    "release": "",
    "session": "",
    "user": "",
    "user_id_type": "",
    "prompt_name": "",
    "prompt_version": "",
    "prompt_label": "",
    "tag": "",
}

# Metrics whose column expression emits a 0/1 indicator per row. The
# averaging aggregations get rescaled to a percentage at query time via
# ``rescale_rate_to_percent`` so the result matches the ``%`` unit.
_RATE_INDICATOR_METRICS = frozenset({"error_rate"})

# Metrics that are non-numeric identifiers — force count_distinct aggregation
_COUNT_DISTINCT_METRICS = frozenset(
    {
        "project",
        "session",
        "user",
        "user_id_type",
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
        "prompt_name",
        "prompt_version",
        "prompt_label",
        "tag",
    }
)

# Aggregations that produce an "average-like" result (mean, median, any
# percentile). Rate metrics that store a 0/1 indicator per row need their
# averaging result multiplied by 100 so the value matches the declared
# ``%`` unit. sum/count/min/max are intentionally excluded — for a 0/1
# indicator they keep their natural meaning (count of matching rows for
# sum/count; bounded 0/1 for min/max).
AVERAGING_AGGREGATIONS = frozenset(
    {"avg", "median", "p25", "p50", "p75", "p90", "p95", "p99"}
)


def _eval_source_bucket_expr(exclude: str) -> str:
    """Map eval source values to fallback labels for project/dataset breakdowns."""
    buckets: list[tuple[str, str]] = [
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
    ]
    excluded_self = {
        "project": {"tracer"},
        "dataset": {"dataset_evaluation"},
    }.get(exclude, set())
    parts = ["multiIf("]
    for source, label in buckets:
        if source in excluded_self:
            continue
        parts.append(f"e.source = '{source}', '{label}', ")
    parts.append("e.source = '', '(unknown)', ")
    parts.append(f"'(no {exclude})')")
    return "".join(parts)


def eval_pass_expr(score_col: str, output_str_col: str) -> str:
    """SQL predicate: this eval row reads as a pass, by score or by output text."""
    return (
        f"({score_col} >= 1.0 OR lower({output_str_col}) IN "
        f"{sql_str_set(EVAL_TRUTHY_OUTPUTS)})"
    )


def eval_pass_fail_label_expr(score_col: str, output_str_col: str) -> str:
    """Return the canonical public PASS_FAIL label for an eval row."""
    return f"if({eval_pass_expr(score_col, output_str_col)}, 'Passed', 'Failed')"


def _json_string_array_label_expr(json_args: str) -> str:
    """Join non-empty JSON string array elements with ', '."""
    return (
        "arrayStringConcat("
        "arrayFilter(x -> notEmpty(x), "
        "arrayMap(c -> if(JSONType(c) = 'String', JSONExtractString(c), ''), "
        f"JSONExtractArrayRaw({json_args}))), ', ')"
    )


def eval_choice_label_expr(output_str_col: str) -> str:
    """Return a readable breakdown label for a CHOICE/CHOICES eval row.

    Structured evals store a JSON object such as ``{"score": 0.5, "choice":
    "Partial"}`` or ``{"score": 0.5, "choices": ["A", "B"]}`` in
    ``eval_output_str``. Extract the choice label instead of emitting the raw
    JSON blob while preserving legacy bare labels and JSON string arrays.
    """
    nested_choices = _json_string_array_label_expr(f"{output_str_col}, 'choices'")
    bare_choices = _json_string_array_label_expr(output_str_col)
    return (
        "multiIf("
        f"JSONType({output_str_col}, 'choice') = 'String' "
        f"AND notEmpty(JSONExtractString({output_str_col}, 'choice')), "
        f"JSONExtractString({output_str_col}, 'choice'), "
        f"JSONType({output_str_col}, 'choices') = 'Array', "
        f"if(empty({nested_choices}), '(not set)', {nested_choices}), "
        f"JSONType({output_str_col}) = 'Array', "
        f"if(empty({bare_choices}), '(not set)', {bare_choices}), "
        f"JSONHas({output_str_col}, 'choice') "
        f"OR JSONHas({output_str_col}, 'choices'), "
        "'(not set)', "
        f"empty({output_str_col}), '(not set)', "
        f"{output_str_col})"
    )


def eval_fail_expr(score_col: str, output_str_col: str) -> str:
    """SQL predicate: this eval row reads as a fail."""
    return (
        f"({score_col} < 1.0 AND lower({output_str_col}) NOT IN "
        f"{sql_str_set(EVAL_TRUTHY_OUTPUTS)})"
    )


def rescale_rate_to_percent(agg_expr: str, aggregation: str) -> str:
    """Wrap *agg_expr* in ``(... ) * 100`` for averaging aggregations.

    Used by metrics whose column expression emits a 0/1 indicator per
    row (``error_rate``, ``cell_error_rate``, ``success_rate``,
    ``failure_rate``) so widgets that render them with a ``%`` suffix
    show ``42%`` rather than ``0.42%``. Non-averaging aggregations are
    returned unchanged so e.g. ``sum(failure_rate)`` still reports a
    failure count.
    """
    if aggregation in AVERAGING_AGGREGATIONS:
        return f"({agg_expr}) * 100"
    return agg_expr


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


# Aggregations that require a numeric operand. ClickHouse raises "Illegal type
# String of argument for aggregate function ..." when these are applied to a
# text column (e.g. a string custom attribute). ``count`` / ``count_distinct``
# work on any type, so they are NOT listed here.
class InvalidMetricCombinationError(ValueError):
    """A metric's aggregation cannot be applied to its value type.

    e.g. averaging a text custom attribute. The message is user-facing — callers
    surface it per-widget so one nonsensical metric does not fail the whole
    dashboard query.
    """


DISTRIBUTION_QUERY_MODE = "distribution"
DISTRIBUTION_BUCKET_COUNT = 10


def _distribution_edge(low: float, high: float, index: int) -> float:
    """Interior bucket edge; the SQL below compares scores to this same formula."""
    n = DISTRIBUTION_BUCKET_COUNT
    return (low * (n - index) + high * index) / n


def _eval_score_distribution_sql(score_expr: str, body: str) -> str:
    """Bucket one scan of ``body`` into equal-width score buckets over min..max.

    Bucket -1 holds rows with no numeric score, so all buckets together equal
    the time-series ``count()`` over the same FROM/JOIN/WHERE text. A score's
    bucket is the number of interior edges it reaches, so it always sits in
    [edge_i, edge_i+1) of the edges the formatter reports (last bucket closed).
    """
    n = DISTRIBUTION_BUCKET_COUNT
    edges_reached = " + ".join(
        f"(dist_score >= (dist_lo * {n - i} + dist_hi * {i}) / {n})"
        for i in range(1, n)
    )
    return (
        "SELECT bucket_index, any(dist_lo) AS score_min, any(dist_hi) AS score_max, "
        "sum(dist_rows) AS value\nFROM (\n"
        "SELECT dist_rows, dist_lo, dist_hi, multiIf(dist_score IS NULL, -1, "
        f"dist_hi = dist_lo, 0, toInt64({edges_reached})) AS bucket_index\nFROM (\n"
        "SELECT dist_score, dist_rows, min(dist_score) OVER () AS dist_lo, "
        "max(dist_score) OVER () AS dist_hi\nFROM (\n"
        f"SELECT {score_expr} AS dist_score, count() AS dist_rows\n{body}"
        "GROUP BY dist_score\n) AS eval_scores\n) AS eval_score_bounds\n"
        ") AS eval_score_buckets\nGROUP BY bucket_index\nORDER BY bucket_index"
    )


FILTER_OPERATORS: dict[str, str] = {
    "less_than": "< %({prefix}{idx}_val)s",
    "greater_than": "> %({prefix}{idx}_val)s",
    "equal_to": "= %({prefix}{idx}_val)s",
    "not_equal_to": "!= %({prefix}{idx}_val)s",
    "greater_than_or_equal": ">= %({prefix}{idx}_val)s",
    "less_than_or_equal": "<= %({prefix}{idx}_val)s",
    "contains": "IN %({prefix}{idx}_val)s",
    "not_contains": "NOT IN %({prefix}{idx}_val)s",
    "str_contains": "LIKE %({prefix}{idx}_val)s",
    "str_not_contains": "NOT LIKE %({prefix}{idx}_val)s",
    "is_set": "!= ''",
    "is_not_set": "= ''",
    "is_numeric": "!= 0",
    "is_not_numeric": "= 0",
}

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


def calendar_preset_day(
    preset: str, tz_name: str | None, now: datetime
) -> tuple[datetime, datetime]:
    """Return UTC bounds of the whole local day ``today``/``yesterday`` names.

    ``tz_name`` is an IANA zone; ``None`` keeps UTC days. The day ends 1 µs
    before the next local midnight, so a DST day spans 23 h or 25 h.
    """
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
    """Return UTC bounds of ``today``/``yesterday`` as a local day in ``tz_name``.

    Today ends at ``now``; yesterday is the whole local day before it.
    """
    start, end = calendar_preset_day(preset, tz_name, now)
    return (start, now) if preset == "today" else (start, end)


GRANULARITY_TO_CH: dict[str, str] = {
    "minute": "toStartOfMinute",
    "hour": "toStartOfHour",
    "day": "toStartOfDay",
    "week": "toMonday",
    "month": "toStartOfMonth",
    "year": "toStartOfYear",
}


def _prefix_spans_columns(clause: str) -> str:
    """Add 's.' prefix to spans table columns in a WHERE clause for JOINed queries.
    Only prefixes known column names outside SQL string literals, and avoids
    parameter references like ``%(project_ids)s``. Customer attribute keys
    and filter values are data: a key named ``start_time`` must never become
    ``s.start_time`` inside quotes.
    """

    if clause.startswith("/* skill membership */"):
        # The shared compiler owns all subquery aliases. Only qualify the
        # outer composite identity; rewriting nested project/date columns
        # would accidentally correlate a whole-window membership read.
        return re.sub(
            r"\(project_id, trace_id\) ((?:NOT )?IN) \(SELECT project_id, trace_id FROM",
            r"(s.project_id, s.trace_id) \1 (SELECT project_id, trace_id FROM",
            clause,
        )

    # Odd pieces are complete SQL single-quoted literals (including doubled
    # quote escapes); rewrite only the even, executable SQL pieces.
    pieces = re.split(r"('(?:''|[^'])*')", clause)
    for piece_index in range(0, len(pieces), 2):
        sql = pieces[piece_index]
        for col in (
            "project_id",
            "trace_id",
            "_peerdb_is_deleted",
            "start_time",
            "created_at",
            "parent_span_id",
            "end_user_id",
            "trace_session_id",
            "user_id",
            "user_id_type",
            "tags",
        ):
            # Match bare column names not already qualified or inside a
            # ``%(...)s`` parameter placeholder.
            sql = re.sub(
                rf"(?<!\.)(?<!%\()(?<!\w){col}(?!\w)(?!s\))",
                f"s.{col}",
                sql,
            )
        pieces[piece_index] = sql
    return "".join(pieces)


_ID_RESOLVED_NAMES = frozenset(
    {
        "user_count",
        "session_count",
        "user",
        "session",
        "user_id_type",
    }
)

_USER_DIMENSION_NAMES = frozenset({"user_count", "user", "user_id_type"})
_SESSION_DIMENSION_NAMES = frozenset({"session_count", "session"})
_NON_EMPTY_END_USER_PREDICATE = (
    f"(isNotNull(end_user_id) AND end_user_id != toUUID('{NIL_UUID}'))"
)


def _is_missing_user_breakdown(
    raw_value: object,
    user_indices: tuple[int, ...],
    breakdown_count: int,
) -> bool:
    """Return True when a user breakdown value represents an unset user."""
    if raw_value is None:
        return True
    rendered = str(raw_value)
    if breakdown_count == 1:
        return rendered in ("", NIL_UUID)
    parts = rendered.split(" / ")
    return len(parts) == breakdown_count and any(
        parts[idx] in ("", NIL_UUID) for idx in user_indices
    )


# ClickHouse omits materialized columns from sp.*. The current dashboard
# dimensions only use stored columns, so no re-projection is needed.
_MATERIALIZED_DASHBOARD_COLS: tuple[str, ...] = ()


def _touched_survivor_map_subquery(*, remap_table: str, candidate_ids_sql: str) -> str:
    """Build a survivor map only for groups touched by request-scoped ids."""

    return f"""
        SELECT
            any_id,
            argMin(survivor_id, toString(survivor_id)) AS survivor_id
        FROM (
            SELECT
                arrayJoin(
                    arrayDistinct(arrayConcat(groupArray(old_id), [new_id]))
                ) AS any_id,
                argMin(old_id, toString(old_id)) AS survivor_id
            FROM {remap_table} FINAL
            WHERE new_id IN (
                SELECT DISTINCT new_id
                FROM {remap_table} FINAL
                WHERE old_id IN ({candidate_ids_sql})
                   OR new_id IN ({candidate_ids_sql})
            )
            GROUP BY new_id
        )
        GROUP BY any_id
    """


def _resolved_spans_source(
    alias: str | None = None,
    *,
    latest_state: bool = False,
    include_end_user_dimension: bool = False,
    physical_end_user_filter: str = "",
    physical_trace_session_filter: str = "",
    resolve_end_user_id: bool = True,
    resolve_trace_session_id: bool = True,
    eval_roots: str | None = None,
    candidate_source: str = (
        "spans PREWHERE project_id IN %(project_ids)s "
        "AND start_time >= %(start_date)s AND start_time < %(end_date)s"
    ),
) -> str:
    """Return a spans source with user/session ids resolved through id-remap.

    The v2 dashboard may additionally request the curated end-user label/type.
    Resolve those from the project-scoped ``end_users`` table rather than the
    optional ``end_users_dict``: ``FINAL`` selects the newest entity version,
    the tombstone predicate keeps only live rows, and the same survivor map used
    for spans collapses pre/post-cutover ids without fan-out.
    """
    out_alias = alias or "spans"
    remap_ctes: list[str] = []
    eu_join = ""
    resolved_eu = "sp.end_user_id"
    if resolve_end_user_id:
        candidate_eu_sql = (
            "SELECT DISTINCT end_user_id FROM dashboard_candidate_end_user_ids"
        )
        eu_map = _touched_survivor_map_subquery(
            remap_table="end_user_id_remap",
            candidate_ids_sql=candidate_eu_sql,
        )
        remap_ctes.extend(
            (
                "dashboard_candidate_end_user_ids AS ("
                f"SELECT DISTINCT end_user_id FROM {candidate_source} "
                "WHERE isNotNull(end_user_id) "
                f"AND end_user_id != toUUID('{NIL_UUID}')"
                ")",
                f"eu_survivor_map AS ({eu_map})",
            )
        )
        eu_join = (
            "LEFT JOIN eu_survivor_map AS eu_remap ON sp.end_user_id = eu_remap.any_id"
        )
        resolved_eu = resolved_id_expr("sp.end_user_id", "eu_remap")

    ts_join = ""
    resolved_ts = "sp.trace_session_id"
    if resolve_trace_session_id:
        candidate_ts_sql = (
            "SELECT DISTINCT trace_session_id "
            "FROM dashboard_candidate_trace_session_ids"
        )
        ts_map = _touched_survivor_map_subquery(
            remap_table="trace_session_id_remap",
            candidate_ids_sql=candidate_ts_sql,
        )
        remap_ctes.extend(
            (
                "dashboard_candidate_trace_session_ids AS ("
                f"SELECT DISTINCT trace_session_id FROM {candidate_source} "
                "WHERE isNotNull(trace_session_id) "
                f"AND trace_session_id != toUUID('{NIL_UUID}')"
                ")",
                f"ts_survivor_map AS ({ts_map})",
            )
        )
        ts_join = (
            "LEFT JOIN ts_survivor_map AS ts_remap "
            "ON sp.trace_session_id = ts_remap.any_id"
        )
        resolved_ts = resolved_id_expr("sp.trace_session_id", "ts_remap")

    excluded_columns = ["project_id"]
    projected_columns = [f"sp.{c} AS {c}" for c in _MATERIALIZED_DASHBOARD_COLS]
    if resolve_end_user_id:
        excluded_columns.append("end_user_id")
        projected_columns.append(f"{resolved_eu} AS end_user_id")
    if resolve_trace_session_id:
        excluded_columns.append("trace_session_id")
        projected_columns.append(f"{resolved_ts} AS trace_session_id")

    dimension_join = ""
    if include_end_user_dimension:
        resolved_curated_eu = resolved_id_expr("eu.end_user_id", "eu_dimension_remap")
        exact_or_latest = f"tuple(eu.end_user_id = {resolved_curated_eu}, eu.version)"
        dimension_join = (
            "LEFT JOIN ("
            "SELECT "
            "eu.project_id AS project_id, "
            f"{resolved_curated_eu} AS resolved_end_user_id, "
            f"argMax(eu.user_id, {exact_or_latest}) AS user_id, "
            f"argMax(tuple(eu.user_id_type), {exact_or_latest}).1 AS user_id_type "
            "FROM end_users AS eu FINAL "
            "LEFT JOIN eu_survivor_map AS eu_dimension_remap "
            "ON eu.end_user_id = eu_dimension_remap.any_id "
            "WHERE eu.project_id IN %(project_ids)s "
            "AND eu.is_deleted = 0 "
            "GROUP BY project_id, resolved_end_user_id"
            ") AS eu_dimension "
            "ON sp.project_id = eu_dimension.project_id "
            f"AND {resolved_eu} = eu_dimension.resolved_end_user_id"
        )
        projected_columns.extend(
            (
                "ifNull(eu_dimension.user_id, '') AS user_id",
                "ifNull(eu_dimension.user_id_type, '') AS user_id_type",
            )
        )

    # A positive curated-user filter can be resolved to a finite set of raw
    # span end_user_id values before the wide span row is enriched. Keeping
    # this predicate inside the derived source lets ClickHouse use the
    # existing project/time primary key and end_user_id bloom/projection. The
    # outer predicate is deliberately retained as a semantic guard.
    inner_scope = ""
    physical_filters = [
        predicate
        for predicate in (physical_end_user_filter, physical_trace_session_filter)
        if predicate
    ]
    if physical_filters:
        inner_scope = (
            " PREWHERE sp.project_id IN %(project_ids)s "
            "AND sp.start_time >= %(start_date)s "
            "AND sp.start_time < %(end_date)s "
            "WHERE sp._peerdb_is_deleted = 0"
            + "".join(f" AND ({predicate})" for predicate in physical_filters)
        )

    additional_projection = (
        f", {', '.join(projected_columns)}" if projected_columns else ""
    )
    spans_source = "spans AS sp FINAL" if latest_state else "spans AS sp"
    if eval_roots is not None:
        spans_source = f"({eval_roots}) AS sp"
    with_clause = f"WITH {', '.join(remap_ctes)} " if remap_ctes else ""
    return (
        f"({with_clause}SELECT sp.project_id AS project_id, "
        f"sp.* EXCEPT ({', '.join(excluded_columns)})"
        f"{additional_projection} "
        f"FROM {spans_source} {eu_join} {ts_join} {dimension_join}"
        f"{inner_scope}) AS {out_alias}"
    )


class DashboardQueryBuilder:
    """Translates a widget query_config into ClickHouse SQL.

    Does NOT extend BaseQueryBuilder because it operates on multiple
    project_ids and builds multiple queries (one per metric).
    """

    # The legacy dashboard can still run against the CDC schema, where curated
    # user labels are dictionary-backed. The v2 subclass flips this on because
    # the direct-write ``end_users`` table is authoritative there.
    _direct_end_users_available: bool = False

    # The v1 dashboard retains the deployed trace dictionary. The direct-write
    # v2 subclass resolves annotation trace ownership from the authoritative
    # ``traces`` table so a locked read-only role needs no dictionary grants.
    _direct_trace_project_scope_available: bool = False

    # The legacy spans table is partitioned by created_at, so event-time
    # dashboard reads need a redundant created_at lower bound to prune old
    # partitions. The CH25 subclass disables this: its spans table is
    # partitioned by start_time, and retaining the legacy predicate prevents
    # eligible queries from reading the root-span projection.
    _spans_partitioned_by_created_at: bool = True

    # Use native sorting-key expressions so FINAL can prune by the sparse index.
    _eval_span_storage_key = "project_id, toDate(created_at), trace_id, id"
    _eval_root_tiebreaker = "toDate(s.created_at)"

    # Direct-write CH25 spans are a ReplacingMergeTree. Callers may opt into a
    # latest-state source where correctness requires version collapse; the
    # latency-sensitive dashboard path keeps this off and reports that raw
    # physical-window provenance explicitly.
    _latest_state_spans_required: bool = False

    # Adds one whole-window row per series (``is_period_aggregate = 1``) to the
    # bucketed metric statements; ``format_results`` publishes it as the
    # series' ``aggregate_value``.
    include_period_aggregate: bool = False

    _DIRECT_USER_METRIC_EXPRESSIONS = {
        # Preserve the dictionary path's missing-label fallback: a live span
        # with an unresolved curated row still counts by its stable user UUID.
        "user_count": (
            "if(end_user_id IS NULL "
            "OR end_user_id = toUUID('00000000-0000-0000-0000-000000000000'), "
            "NULL, if(user_id = '', toString(assumeNotNull(end_user_id)), user_id))"
        ),
        "user": "if(user_id = '', toString(end_user_id), user_id)",
        "user_id_type": "user_id_type",
    }

    _DIRECT_USER_BREAKDOWN_EXPRESSIONS = {
        "user": "if(user_id = '', toString(end_user_id), user_id)",
        "user_id_type": "user_id_type",
    }

    def __init__(self, query_config: dict) -> None:
        self.config = query_config
        self.project_ids = query_config.get("project_ids", [])
        self.organization_id = query_config.get("organization_id", "")
        self.workspace_id = query_config.get("workspace_id", "")
        self.granularity = query_config.get("granularity", "day")
        self.metrics = query_config.get("metrics", [])
        self.global_filters = query_config.get("filters", [])
        self.breakdowns = query_config.get("breakdowns", [])
        self.group_by = query_config.get("group_by")
        self._legacy_annotation_aggregations = {}
        raw_annotation_labels = query_config.get("annotation_label_ids_by_project")
        self.annotation_label_ids_by_project = (
            {
                str(project_id): tuple(
                    dict.fromkeys(str(label_id) for label_id in label_ids)
                )
                for project_id, label_ids in raw_annotation_labels.items()
            }
            if isinstance(raw_annotation_labels, dict)
            else None
        )

    def _resolve_eval_template_identity(
        self, payload: dict, fallback_identifier: str
    ) -> str:
        """Resolve a registry eval definition to the usage-table template ID.

        The public catalog distinguishes configured evals from templates. A
        configured eval UUID is not a template UUID, even though both share
        the same native dashboard metric family.
        """

        from tracer.utils.eval_helpers import resolve_eval_template_id

        property_id = str(payload.get("property_id") or "")
        if not property_id:
            return resolve_eval_template_id(
                fallback_identifier, organization_id=self.organization_id
            )

        from tracer.utils.property_registry import parse_property_registry_id

        try:
            decoded = parse_property_registry_id(property_id)
        except ValueError as exc:
            raise InvalidMetricCombinationError(
                "Invalid eval property identity."
            ) from exc

        definition_id = decoded["metric_name"]
        if decoded["property_kind"] == "eval_config":
            from tracer.models.custom_eval_config import CustomEvalConfig

            configs = CustomEvalConfig.objects.filter(
                id=definition_id,
                deleted=False,
                eval_template__deleted=False,
            )
            if self.organization_id:
                configs = configs.filter(project__organization_id=self.organization_id)
            if self.workspace_id:
                configs = configs.filter(project__workspace_id=self.workspace_id)
            if self.project_ids:
                configs = configs.filter(project_id__in=self.project_ids)
            template_id = configs.values_list("eval_template_id", flat=True).first()
        elif decoded["property_kind"] == "eval_template":
            from django.db.models import Q

            from model_hub.models.choices import OwnerChoices
            from model_hub.models.evals_metric import EvalTemplate

            templates = EvalTemplate.no_workspace_objects.filter(
                id=definition_id,
                deleted=False,
            )
            if self.organization_id:
                # Dashboard discovery, the eval list, and configured project
                # evals all expose global system templates. Preserve tenant
                # isolation for customer-owned templates while accepting that
                # shared system identity at query time as well.
                templates = templates.filter(
                    Q(organization_id=self.organization_id)
                    | Q(
                        organization_id__isnull=True,
                        owner=OwnerChoices.SYSTEM.value,
                    )
                )
            template_id = templates.values_list("id", flat=True).first()
        elif decoded["property_kind"] == "eval":
            # Read-only compatibility identities predate the config/template
            # split. Preserve their legacy resolution without publishing them
            # from new discovery responses.
            template_id = resolve_eval_template_id(
                definition_id, organization_id=self.organization_id
            )
        else:
            template_id = None

        if not template_id:
            raise InvalidMetricCombinationError(
                "The selected evaluation is not available in this workspace."
            )
        return str(template_id)

    # ------------------------------------------------------------------
    # Time range
    # ------------------------------------------------------------------

    def parse_time_range(self) -> tuple[datetime, datetime]:
        """Parse time range from preset or custom start/end."""
        tr = self.config.get("time_range") or self.config.get("timeRange") or {}
        preset = tr.get("preset")
        custom_start = tr.get("custom_start")
        custom_end = tr.get("custom_end")

        now = datetime.now(UTC)

        if custom_start and custom_end:
            return _parse_dt(custom_start), _parse_dt(custom_end)

        if preset in CALENDAR_PRESETS:
            return resolve_calendar_preset(preset, tr.get("timezone"), now)

        delta = PRESET_RANGES.get(preset)
        if delta:
            return now - delta, now

        # Default: last 30 days
        return now - timedelta(days=30), now

    # ------------------------------------------------------------------
    # Single-metric query
    # ------------------------------------------------------------------

    def _time_bucket_select(self, bucket_fn: str, column: str) -> str:
        return f"{bucket_fn}({column}) AS time_bucket" + period_aggregate_select(
            self.include_period_aggregate
        )

    def _group_by(self, columns: list[str]) -> str:
        return period_aggregate_group_by(columns, self.include_period_aggregate)

    def build_metric_query(self, metric: dict) -> tuple[str, dict]:
        """Build ClickHouse SQL for a single metric.

        Returns:
            (sql_string, params_dict)
        """
        skill_dimensions = [
            bd
            for bd in self.breakdowns
            if bd.get("type", "system_metric") == "system_metric"
            and bd.get("name")
            in {"skill", "skill_version", "skill_agent", "skill_file"}
        ]
        if skill_dimensions:
            return self._build_skill_cohort_metric(metric, skill_dimensions)
        metric_type = metric.get("type", "system_metric")
        metric_name = metric.get("id") or metric.get("name", "")
        aggregation = metric.get("aggregation", "avg")
        per_metric_filters = metric.get("filters", [])
        from tracer.services.clickhouse.query_builders.filters import is_skill_filter

        if metric_type in {"eval_metric", "annotation_metric"} and any(
            is_skill_filter(item.get("canonical_filter", item))
            for item in self.global_filters + per_metric_filters
        ):
            # Those metric sources have their own membership adapters; until
            # they preserve grouped SKILL leaves, never silently drop them.
            raise InvalidMetricCombinationError(
                "SKILL filters on eval/annotation dashboard metrics are not yet supported."
            )

        start_date, end_date = self.parse_time_range()
        bucket_fn = GRANULARITY_TO_CH.get(self.granularity, "toStartOfDay")

        params: dict[str, Any] = {
            "project_ids": self.project_ids,
            "start_date": start_date,
            "end_date": end_date,
        }

        if metric_type == "system_metric":
            # Normalize to lowercase for case-insensitive lookup
            metric_name_lower = metric_name.lower() if metric_name else metric_name
            if metric_name_lower in SYSTEM_METRICS:
                metric_name = metric_name_lower
            else:
                self._reject_unknown_cataloged_system_dimension(
                    metric,
                    metric_name,
                    role="metric",
                )
            sql, params = self._build_system_metric_query(
                metric_name, aggregation, bucket_fn, per_metric_filters, params
            )
        elif metric_type == "eval_metric":
            sql, params = self._build_eval_metric_query(
                metric, aggregation, bucket_fn, per_metric_filters, params
            )
            # Primary and companion elections both depend on the exact endpoints.
            sql = exact_datetime_bounds_in_sql(sql, params, ("start_date", "end_date"))
            return sql, params
        elif metric_type == "annotation_metric":
            sql, params = self._build_annotation_metric_query(
                metric, aggregation, bucket_fn, per_metric_filters, params
            )
        elif metric_type == "custom_attribute":
            sql, params = self._build_custom_attr_query(
                metric, aggregation, bucket_fn, per_metric_filters, params
            )
        else:
            raise ValueError(f"Unknown metric type: {metric_type}")

        # The same request window scopes both the result and any nested
        # candidate/replay scans. Render it after composing those sources so
        # an empty-text attribute match cannot disappear in an inner query.
        return filtered_window_statement(
            sql,
            params,
            (
                item["canonical_filter"]
                for item in self.global_filters + per_metric_filters
                if isinstance(item.get("canonical_filter"), dict)
                and (
                    not self._is_presence_filter(item)
                    or self._trace_presence_filter_name(item)
                )
            ),
        )

    def _build_skill_cohort_metric(
        self, metric: dict, dimensions: list[dict]
    ) -> tuple[str, dict]:
        """Cohorts cannot use the ordinary per-span dashboard aggregation.

        Unsupported combinations fail visibly rather than silently counting
        load spans, averaging per-project percentiles or summing overlaps.
        """
        from tracer.services.clickhouse.query_builders.time_series import (
            TimeSeriesQueryBuilder,
        )

        if (
            len(self.project_ids) != 1
            or len(dimensions) != 1
            or len(self.breakdowns) != 1
        ):
            raise InvalidMetricCombinationError(
                "Skill cohorts currently require one project and one skill breakdown."
            )
        if metric.get("type", "system_metric") != "system_metric":
            raise InvalidMetricCombinationError(
                "This metric is not supported for skill cohorts."
            )
        name = str(metric.get("id") or metric.get("name", "")).lower()
        aggregation = metric.get("aggregation", "avg")
        expressions = {
            ("trace_count", "count_distinct"): "traces",
            ("traces", "count_distinct"): "traces",
            ("failed_requests", "count"): "failed_requests",
            ("failed_requests", "avg"): "failed_request_rate",
            ("latency", "p50"): "latency_p50",
            ("latency", "p95"): "latency_p95",
            ("cost", "avg"): "cost_per_trace",
            ("cost", "sum"): "total_cost",
            ("tokens", "avg"): "tokens_per_trace",
            ("tokens", "sum"): "total_tokens",
        }
        expression = expressions.get((name, aggregation))
        if expression is None:
            raise InvalidMetricCombinationError(
                "Choose traces, failed requests, root latency p50/p95, or cost/tokens per trace for a skill cohort."
            )
        filters = []
        for item in self.global_filters + metric.get("filters", []):
            if item.get("source", "traces") not in {"traces", ""}:
                raise InvalidMetricCombinationError(
                    "Skill cohorts require trace-source filters."
                )
            canonical = item.get("canonical_filter", item)
            if "filter_config" not in canonical:
                raise InvalidMetricCombinationError(
                    "Skill cohorts require canonical filters."
                )
            filters.append(canonical)
        start, end = self.parse_time_range()
        builder = TimeSeriesQueryBuilder(
            project_id=str(self.project_ids[0]),
            filters=filters,
            interval=self.granularity,
            start_date=start,
            end_date=end,
            observe_type="trace",
            exact_snapshot=True,
        )
        sql, params = builder.build_skill_cohort_query(dimension=dimensions[0]["name"])
        return (
            "SELECT time_bucket, cohort_key AS breakdown_value, "
            + expression
            + " AS value FROM ("
            + sql
            + ")",
            params,
        )

    @staticmethod
    def _reject_unknown_cataloged_system_dimension(
        payload: dict,
        metric_name: str,
        *,
        role: str,
    ) -> None:
        """Fail closed for an unknown registry-backed system definition.

        Historical widgets without ``property_id`` retain their compatibility
        behavior: an unknown metric may be an old custom attribute and an
        unknown dimension may be ignored. A current Property Registry identity
        is an explicit definition binding, so silently dropping or
        reinterpreting it would make the displayed query disagree with the
        executed query.
        """

        if payload.get("property_id"):
            raise InvalidMetricCombinationError(
                f"Unsupported cataloged system {role}: {metric_name}"
            )

    @staticmethod
    def _presence_filter_name(payload: dict) -> str:
        if (payload.get("metric_type") or payload.get("type")) != "system_metric":
            return ""
        return str(
            payload.get("metric_name") or payload.get("name") or payload.get("id") or ""
        ).lower()

    @classmethod
    def _trace_presence_filter_name(cls, payload: dict) -> str:
        if payload.get("source", "traces") not in ("traces", "", "all", "both"):
            return ""
        return cls._presence_filter_name(payload)

    @classmethod
    def filter_requires_annotation_labels(
        cls, payload: dict, *, trace_only: bool
    ) -> bool:
        # Trace-only snapshots share a worker contract that freezes labels for
        # every annotation presence operator, including comparisons to NULL.
        return cls._trace_presence_filter_name(payload) == "has_annotation" and (
            trace_only or cls._presence_filter_constant(payload) is None
        )

    @classmethod
    def filter_is_other_source_annotation_presence(cls, payload: dict) -> bool:
        """A has_annotation filter scoped to a source other than traces.

        A trace query leaves it out of its SQL; a worker that does not check
        the filter's source applies it to trace rows.
        """
        return cls._presence_filter_name(
            payload
        ) == "has_annotation" and not cls._trace_presence_filter_name(payload)

    @classmethod
    def _is_presence_filter(cls, payload: dict) -> bool:
        return cls._presence_filter_name(payload) in PRESENCE_SYSTEM_METRIC_FILTERS

    @staticmethod
    def _presence_filter_operation(payload: dict) -> str:
        operation = str(payload.get("operator") or "")
        return _PRESENCE_FILTER_OP_ALIAS.get(operation, operation)

    @classmethod
    def _presence_filter_constant(cls, payload: dict) -> str | None:
        """Compile a presence operator on one derived relational flag.

        ``has_eval`` / ``has_annotation`` are computed for every row and are
        never NULL, so ``is_not_null`` constrains nothing and ``is_null``
        matches nothing. Returns ``None`` for a value comparison.
        """

        return boolean_meta_presence_condition(cls._presence_filter_operation(payload))

    @classmethod
    def _presence_filter_value(cls, payload: dict, metric_name: str) -> bool:
        """Resolve the requested presence through the shared boolean rule.

        The rule lives in :func:`resolve_boolean_meta_value` and is the same
        one the list, graph and session compilers use; keeping a second copy
        here is what let the dashboard and the list routes drift apart in the
        first place. Only the error class differs, because this builder's
        readers surface the message per widget.
        """

        try:
            return resolve_boolean_meta_value(
                metric_name,
                payload.get("value"),
                cls._presence_filter_operation(payload),
            )
        except BooleanMetaFilterShapeError as exc:
            raise InvalidMetricCombinationError(str(exc)) from exc

    def _eval_presence_relation(self) -> str:
        """Return exact project+trace identities with a latest-live eval row."""

        table, _ = eval_logger_source()
        version_column = eval_logger_version_column(table)
        live_columns = eval_logger_live_state_columns(table)
        _, live_predicate = eval_logger_source(
            "latest_eval",
            include_cdc_tombstone_guard=True,
            table=table,
        )
        projection = ", ".join(f"eval_scan.{column}" for column in live_columns)
        latest_evals = f"""
            SELECT
                eval_scan.id,
                eval_scan.trace_id,
                {projection}
            FROM {table} AS eval_scan
            WHERE eval_scan.trace_id IS NOT NULL
              AND eval_scan.trace_id !=
                  toUUID('00000000-0000-0000-0000-000000000000')
            ORDER BY eval_scan.{version_column} DESC
            LIMIT 1 BY eval_scan.id
        """

        if self._direct_trace_project_scope_available:
            scoped_traces = latest_live_project_traces_sql()
            return f"""
                WITH dashboard_presence_traces AS ({scoped_traces})
                SELECT DISTINCT tuple(
                    toString(dashboard_presence_trace.project_id),
                    toString(latest_eval.trace_id)
                )
                FROM ({latest_evals}) AS latest_eval
                INNER JOIN dashboard_presence_traces AS dashboard_presence_trace
                  ON dashboard_presence_trace.trace_id = latest_eval.trace_id
                WHERE {live_predicate}
            """

        # The legacy dashboard retains the deployed trace dictionary.  The
        # direct-write builder above deliberately avoids it because the locked
        # production read role has no dictionary grants.
        return f"""
            SELECT DISTINCT tuple(
                toString(dictGet('trace_dict', 'project_id', latest_eval.trace_id)),
                toString(latest_eval.trace_id)
            )
            FROM ({latest_evals}) AS latest_eval
            WHERE {live_predicate}
              AND dictGet('trace_dict', 'project_id', latest_eval.trace_id)
                  IN %(project_ids)s
        """

    def _annotation_presence_relation(self, params: dict[str, Any]) -> str:
        """Return identities complete for every configured project label.

        The authoritative label set is materialized from PostgreSQL after the
        project scope is authorized and is part of the exact-snapshot cache
        identity.  Missing metadata must fail closed; a simple Score-existence
        relation would make dashboard F6 disagree with trace/span/session APIs.
        """

        label_map = self.annotation_label_ids_by_project
        if label_map is None:
            raise InvalidMetricCombinationError(
                "Annotation completeness metadata is unavailable."
            )

        project_ids = tuple(dict.fromkeys(str(value) for value in self.project_ids))
        if any(project_id not in label_map for project_id in project_ids):
            raise InvalidMetricCombinationError(
                "Annotation completeness metadata is incomplete."
            )

        branches: list[str] = []
        organization_clause = ""
        for index, project_id in enumerate(project_ids):
            label_ids = label_map[project_id]
            if not label_ids:
                continue
            if self.organization_id and not organization_clause:
                params["annotation_presence_organization"] = str(self.organization_id)
                organization_clause = (
                    "AND annotation_presence.organization_id = "
                    "toUUID(%(annotation_presence_organization)s)"
                )

            project_param = f"annotation_presence_project_{index}"
            project_scope_param = f"annotation_presence_project_scope_{index}"
            labels_param = f"annotation_presence_labels_{index}"
            label_count_param = f"annotation_presence_label_count_{index}"
            params[project_param] = project_id
            params[project_scope_param] = (project_id,)
            params[labels_param] = label_ids
            params[label_count_param] = len(label_ids)
            live_project_traces = latest_live_project_traces_sql(
                project_ids_param=project_scope_param
            )
            branches.append(
                f"""
                SELECT tuple(
                    toString(annotation_presence.tracer_project_id),
                    if(
                        annotation_presence_trace.project_id =
                            annotation_presence.tracer_project_id,
                        toString(annotation_presence_trace.trace_id),
                        annotation_presence_span.trace_id
                    )
                )
                FROM model_hub_score AS annotation_presence FINAL
                LEFT JOIN (
                    {live_project_traces}
                ) AS annotation_presence_trace
                  ON annotation_presence_trace.project_id =
                        annotation_presence.tracer_project_id
                 AND annotation_presence_trace.trace_id =
                        annotation_presence.trace_id
                LEFT JOIN (
                    SELECT project_id, id, trace_id
                    FROM spans FINAL
                    PREWHERE project_id = toUUID(%({project_param})s)
                    WHERE _peerdb_is_deleted = 0
                ) AS annotation_presence_span
                  ON annotation_presence_span.project_id =
                        annotation_presence.tracer_project_id
                 AND annotation_presence_span.id =
                        annotation_presence.observation_span_id
                PREWHERE annotation_presence.tracer_project_id =
                    toUUID(%({project_param})s)
                WHERE annotation_presence._peerdb_is_deleted = 0
                  AND annotation_presence.deleted = 0
                  {organization_clause}
                  AND annotation_presence.label_id IN %({labels_param})s
                  AND (
                        annotation_presence_trace.project_id =
                            annotation_presence.tracer_project_id
                        OR annotation_presence_span.trace_id != ''
                  )
                GROUP BY
                    annotation_presence.tracer_project_id,
                    if(
                        annotation_presence_trace.project_id =
                            annotation_presence.tracer_project_id,
                        toString(annotation_presence_trace.trace_id),
                        annotation_presence_span.trace_id
                    )
                HAVING uniqExact(annotation_presence.label_id) =
                    %({label_count_param})s
                """
            )

        if not branches:
            return "SELECT tuple('', '') WHERE 0"
        return " UNION ALL ".join(branches)

    def _build_presence_filter_predicates(
        self,
        filters: list[dict],
        *,
        outer_project_expr: str,
        outer_trace_expr: str,
        params: dict[str, Any],
    ) -> list[str]:
        """Compile every boolean relation leaf without silently dropping it."""

        predicates: list[str] = []
        for payload in filters:
            metric_name = self._trace_presence_filter_name(payload)
            if metric_name not in PRESENCE_SYSTEM_METRIC_FILTERS:
                continue
            constant = self._presence_filter_constant(payload)
            if constant is not None:
                predicates.append(constant)
                continue
            required = self._presence_filter_value(payload, metric_name)
            relation = (
                self._eval_presence_relation()
                if metric_name == "has_eval"
                else self._annotation_presence_relation(params)
            )
            membership = "IN" if required else "NOT IN"
            predicates.append(
                f"(notEmpty(toString({outer_trace_expr})) AND "
                f"toString({outer_project_expr}) != "
                "'00000000-0000-0000-0000-000000000000' AND "
                f"tuple(toString({outer_project_expr}), "
                f"toString({outer_trace_expr})) {membership} ({relation}))"
            )
        return predicates

    def _build_tags_filter_predicate(
        self,
        payload: dict,
        *,
        param_prefix: str,
        index: int,
        params: dict[str, Any],
        alias: str | None = None,
    ) -> str:
        """Compile the cataloged ``tags`` array system filter without row fan-out."""

        from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
            _json_array_membership_predicate,
            _normalize_json_array_values,
        )

        raw_op = str(payload.get("operator") or "")
        canonical_op = _TAGS_FILTER_OP_ALIAS.get(raw_op, raw_op)
        raw_value = payload.get("value")
        if (
            canonical_op in {"contains", "not_contains"}
            and not isinstance(raw_value, list)
            and raw_value is not None
            and raw_op in {"equal_to", "not_equal_to", "equals", "not_equals"}
        ):
            raw_value = [raw_value]
        try:
            operation, values = _normalize_json_array_values(
                {"filter_op": canonical_op, "filter_value": raw_value}
            )
        except ValueError as exc:
            raise InvalidMetricCombinationError(str(exc)) from exc

        tags_col = f"{alias}.tags" if alias else "tags"
        exists = f"toString(JSONType({tags_col})) = 'Array'"
        array_expression = f"JSONExtractArrayRaw({tags_col})"
        if operation == "is_not_null":
            return f"(({exists}) AND notEmpty({array_expression}))"
        if operation == "is_null":
            return f"(NOT (({exists}) AND notEmpty({array_expression})))"

        contains_sql, values_params = _json_array_membership_predicate(
            array_expression=array_expression,
            values=values,
            operation="contains",
            index=index,
        )
        item_alias = f"latest_json_item_{index}"
        string_param = f"latest_filter_json_{index}_string"
        if string_param in values_params:
            contains_sql = (
                f"({contains_sql}) OR arrayExists({item_alias} -> "
                f"toString(JSONType({item_alias})) = 'Object' "
                f"AND JSONExtractString({item_alias}, 'name') "
                f"IN %({string_param})s, {array_expression})"
            )
        base_prefix = f"latest_filter_json_{index}_"
        for old_name in sorted(values_params, key=len, reverse=True):
            suffix = old_name.removeprefix(base_prefix)
            new_name = f"{param_prefix}_{suffix}"
            contains_sql = contains_sql.replace(f"%({old_name})s", f"%({new_name})s")
            params[new_name] = values_params[old_name]
        if operation == "not_contains":
            return f"(({tags_col} = '') OR (({exists}) AND NOT ({contains_sql})))"
        return f"(({exists}) AND ({contains_sql}))"

    def _names_reference_id(self, *names: str | None) -> bool:
        return any(
            (n or "").lower() in _ID_RESOLVED_NAMES for n in names if n is not None
        )

    def _query_references_id(
        self, metric_name: str | None, per_metric_filters: list[dict]
    ) -> bool:
        if self._names_reference_id(metric_name):
            return True
        for bd in self.breakdowns:
            if bd.get("type", "system_metric") != "system_metric":
                continue
            if self._names_reference_id(bd.get("name"), bd.get("id")):
                return True
        for f in self.global_filters + (per_metric_filters or []):
            f_type = f.get("metric_type") or f.get("type", "")
            if f_type and f_type != "system_metric":
                continue
            if self._names_reference_id(
                f.get("metric_name"), f.get("name"), f.get("id")
            ):
                return True
        return False

    def _query_references_user_dimension(
        self, metric_name: str | None, per_metric_filters: list[dict]
    ) -> bool:
        """Whether this query needs a curated user label/type, not only its id."""

        def is_user_dimension(*names: str | None) -> bool:
            return any(
                (name or "").lower() in _USER_DIMENSION_NAMES
                for name in names
                if name is not None
            )

        if is_user_dimension(metric_name):
            return True
        for breakdown in self.breakdowns:
            if breakdown.get("type", "system_metric") != "system_metric":
                continue
            if is_user_dimension(breakdown.get("name"), breakdown.get("id")):
                return True
        for item in self.global_filters + (per_metric_filters or []):
            filter_type = item.get("metric_type") or item.get("type", "")
            if filter_type and filter_type != "system_metric":
                continue
            if is_user_dimension(
                item.get("metric_name"), item.get("name"), item.get("id")
            ):
                return True
        return False

    def _query_references_session_dimension(
        self, metric_name: str | None, per_metric_filters: list[dict]
    ) -> bool:
        """Whether this query needs remap resolution for a session id."""

        def is_session_dimension(*names: str | None) -> bool:
            return any(
                (name or "").lower() in _SESSION_DIMENSION_NAMES
                for name in names
                if name is not None
            )

        if is_session_dimension(metric_name):
            return True
        for breakdown in self.breakdowns:
            if breakdown.get("type", "system_metric") != "system_metric":
                continue
            if is_session_dimension(breakdown.get("name"), breakdown.get("id")):
                return True
        for item in self.global_filters + (per_metric_filters or []):
            filter_type = item.get("metric_type") or item.get("type", "")
            if filter_type and filter_type != "system_metric":
                continue
            if is_session_dimension(
                item.get("metric_name"), item.get("name"), item.get("id")
            ):
                return True
        return False

    def _direct_user_physical_span_filter(
        self,
        per_metric_filters: list[dict],
        params: dict[str, Any] | None,
    ) -> str:
        """Resolve positive curated-user filters before scanning ``spans``.

        The public ``user`` dimension is an external label when a current live
        ``end_users`` row exists, otherwise the remap survivor UUID string.
        Resolve that exact value on the small project-scoped dimension first,
        expand every matched survivor to all old/new physical ids, and return
        a raw ``sp.end_user_id`` membership predicate. Negative/set filters
        retain the existing exact enrichment path because their candidate set
        can be effectively the whole tenant.
        """

        if not self._direct_end_users_available or params is None:
            return ""

        match_conditions: list[str] = []
        fallback_uuid_sets: list[set[str]] = []
        supported_operations = frozenset({"equal_to", "contains"})
        for filter_index, item in enumerate(
            self.global_filters + (per_metric_filters or [])
        ):
            if item.get("source", "traces") not in ("traces", ""):
                continue
            filter_type = item.get("metric_type") or item.get("type", "")
            filter_name = (
                item.get("metric_name") or item.get("name") or item.get("id", "")
            ).lower()
            operation = item.get("operator", "")
            value = item.get("value")
            if (
                filter_type != "system_metric"
                or filter_name != "user"
                or operation not in supported_operations
                or value is None
                or value == ""
                or value == []
            ):
                continue

            parameter_key = f"direct_user_filter_{filter_index}_val"
            operator = _get_operator_symbol(operation)
            if not operator:
                continue
            params[parameter_key] = _coerce_string_filter_value(value, operation)
            match_conditions.append(
                "if(curated_user_id = '', toString(resolved_end_user_id), "
                "curated_user_id) "
                f"{operator} %({parameter_key})s"
            )
            raw_values = value if isinstance(value, list) else [value]
            fallback_values: set[str] = set()
            for raw_value in raw_values:
                if not isinstance(raw_value, str):
                    continue
                try:
                    fallback_values.add(str(UUID(raw_value)))
                except ValueError:
                    continue
            fallback_uuid_sets.append(fallback_values)

        if not match_conditions:
            return ""

        dimension_candidate_ids = """
            SELECT filtered_dimension_candidate.end_user_id
            FROM end_users AS filtered_dimension_candidate FINAL
            WHERE filtered_dimension_candidate.project_id IN %(project_ids)s
              AND filtered_dimension_candidate.is_deleted = 0
        """
        dimension_remap = _touched_survivor_map_subquery(
            remap_table="end_user_id_remap",
            candidate_ids_sql=dimension_candidate_ids,
        )
        resolved_dimension_id = resolved_id_expr(
            "filtered_eu.end_user_id", "filtered_eu_remap"
        )
        exact_or_latest = (
            "tuple(filtered_eu.end_user_id = "
            f"{resolved_dimension_id}, filtered_eu.version)"
        )
        filtered_dimension = f"""
            SELECT
                filtered_eu.project_id AS project_id,
                {resolved_dimension_id} AS resolved_end_user_id,
                argMax(filtered_eu.user_id, {exact_or_latest}) AS curated_user_id
            FROM end_users AS filtered_eu FINAL
            LEFT JOIN ({dimension_remap}) AS filtered_eu_remap
              ON filtered_eu.end_user_id = filtered_eu_remap.any_id
            WHERE filtered_eu.project_id IN %(project_ids)s
              AND filtered_eu.is_deleted = 0
            GROUP BY project_id, resolved_end_user_id
            HAVING {" AND ".join(match_conditions)}
        """
        physical_id = (
            "if(user_filter_physical_map.any_id IS NULL "
            f"OR user_filter_physical_map.any_id = toUUID('{NIL_UUID}'), "
            "matched_user.resolved_end_user_id, user_filter_physical_map.any_id)"
        )
        curated_membership = f"""(sp.project_id, sp.end_user_id) IN (
            SELECT DISTINCT
                matched_user.project_id AS project_id,
                {physical_id} AS physical_end_user_id
            FROM ({filtered_dimension}) AS matched_user
            LEFT JOIN ({dimension_remap}) AS user_filter_physical_map
              ON user_filter_physical_map.survivor_id =
                 matched_user.resolved_end_user_id
        )"""

        # A missing curated row falls back to the *resolved survivor UUID*
        # string. Membership operators can preserve that contract without a
        # broad span scan: intersect UUID literals across multiple filters,
        # expand each surviving survivor through the remap, then let the outer
        # exact predicate reject any over-inclusive physical candidate.
        fallback_uuid_values = (
            set.intersection(*fallback_uuid_sets) if fallback_uuid_sets else set()
        )
        if len(fallback_uuid_values) > 64:
            # A large UUID candidate set is not safe to partially optimize:
            # omitting missing/tombstoned dimension rows would change public
            # fallback semantics. Keep the original exact outer plan instead.
            for parameter_key in tuple(params):
                if parameter_key.startswith("direct_user_filter_"):
                    params.pop(parameter_key)
            return ""
        if not fallback_uuid_values:
            return curated_membership

        fallback_param_keys: list[str] = []
        for fallback_index, fallback_value in enumerate(sorted(fallback_uuid_values)):
            fallback_key = f"direct_user_fallback_uuid_{fallback_index}"
            params[fallback_key] = fallback_value
            fallback_param_keys.append(fallback_key)
        fallback_tuple = tuple(sorted(fallback_uuid_values))
        params["direct_user_fallback_uuids"] = fallback_tuple
        fallback_map = bounded_survivor_map_subquery(
            "end_user_id_remap",
            candidate_param="direct_user_fallback_uuids",
        )
        literal_branches = " UNION ALL ".join(
            f"SELECT toUUID(%({parameter_key})s) AS physical_end_user_id"
            for parameter_key in fallback_param_keys
        )
        fallback_membership = f"""sp.end_user_id IN (
            SELECT any_id AS physical_end_user_id
            FROM ({fallback_map}) AS fallback_user_physical_map
            WHERE survivor_id IN %(direct_user_fallback_uuids)s
            UNION DISTINCT
            {literal_branches}
        )"""
        return f"({curated_membership} OR {fallback_membership})"

    def _direct_session_physical_span_filter(
        self,
        per_metric_filters: list[dict],
        params: dict[str, Any] | None,
    ) -> str:
        """Resolve finite positive session filters to physical span ids.

        The public session value is the remap survivor UUID. Expand that
        survivor back to every old/new physical id before scanning spans so
        ClickHouse can use the trace_session_id bloom index. The exact outer
        predicate remains in place as a semantic guard.
        """

        if params is None:
            return ""

        candidate_sets: list[set[str]] = []
        supported_operations = frozenset({"equal_to", "contains"})
        for item in self.global_filters + (per_metric_filters or []):
            if item.get("source", "traces") not in ("traces", ""):
                continue
            filter_type = item.get("metric_type") or item.get("type", "")
            filter_name = (
                item.get("metric_name") or item.get("name") or item.get("id", "")
            ).lower()
            operation = item.get("operator", "")
            value = item.get("value")
            if (
                filter_type != "system_metric"
                or filter_name != "session"
                or operation not in supported_operations
                or value is None
                or value == ""
                or value == []
            ):
                continue

            raw_values = value if isinstance(value, list) else [value]
            candidates: set[str] = set()
            for raw_value in raw_values:
                if not isinstance(raw_value, str):
                    continue
                try:
                    candidates.add(str(UUID(raw_value)))
                except ValueError:
                    continue
            candidate_sets.append(candidates)

        if not candidate_sets:
            return ""
        candidate_uuids = set.intersection(*candidate_sets)
        if len(candidate_uuids) > 64:
            return ""
        if not candidate_uuids:
            return "0"

        ordered_candidates = tuple(sorted(candidate_uuids))
        params["direct_session_filter_uuids"] = ordered_candidates
        literal_param_keys: list[str] = []
        for candidate_index, candidate_value in enumerate(ordered_candidates):
            parameter_key = f"direct_session_filter_uuid_{candidate_index}"
            params[parameter_key] = candidate_value
            literal_param_keys.append(parameter_key)

        physical_map = bounded_survivor_map_subquery(
            "trace_session_id_remap",
            candidate_param="direct_session_filter_uuids",
        )
        literal_branches = " UNION ALL ".join(
            f"SELECT toUUID(%({parameter_key})s) AS physical_trace_session_id"
            for parameter_key in literal_param_keys
        )
        return f"""sp.trace_session_id IN (
            SELECT any_id AS physical_trace_session_id
            FROM ({physical_map}) AS session_filter_physical_map
            WHERE survivor_id IN %(direct_session_filter_uuids)s
            UNION DISTINCT
            {literal_branches}
        )"""

    def _maybe_wrap_spans_source_with_saved_tags(
        self,
        base_source: str,
        alias: str,
        *,
        metric_name: str | None = None,
        per_metric_filters: list[dict] | None = None,
    ) -> str:
        return base_source

    def _spans_source(
        self,
        metric_name: str | None,
        per_metric_filters: list[dict],
        alias: str,
        params: dict[str, Any] | None = None,
    ) -> str:
        """Return the spans FROM/JOIN source for the given alias — the id-remap
        resolved derived table when the query references an id, else the bare
        table (so id-free metrics stay byte-identical with zero added joins).

        ``alias`` is ``"spans"`` for the flat ``FROM spans`` shapes (the derived
        table is aliased back to ``spans``) or ``"s"`` for the JOINed shapes.
        """
        if self._query_references_id(metric_name, per_metric_filters):
            resolve_end_user_id = self._query_references_user_dimension(
                metric_name, per_metric_filters
            )
            physical_end_user_filter = self._direct_user_physical_span_filter(
                per_metric_filters, params
            )
            physical_trace_session_filter = self._direct_session_physical_span_filter(
                per_metric_filters, params
            )
            return _resolved_spans_source(
                None if alias == "spans" else alias,
                latest_state=self._latest_state_spans_required,
                include_end_user_dimension=(
                    self._direct_end_users_available
                    and self._query_references_user_dimension(
                        metric_name, per_metric_filters
                    )
                ),
                physical_end_user_filter=physical_end_user_filter,
                physical_trace_session_filter=physical_trace_session_filter,
                resolve_end_user_id=resolve_end_user_id,
                resolve_trace_session_id=self._query_references_session_dimension(
                    metric_name, per_metric_filters
                ),
            )
        if self._latest_state_spans_required:
            return "spans FINAL" if alias == "spans" else f"spans AS {alias} FINAL"
        return "spans" if alias == "spans" else f"spans AS {alias}"

    def _annotation_filter_spans_source(
        self,
        span_filters: list[dict],
        params: dict[str, Any],
    ) -> str:
        """Keep the V1 annotation-filter source byte-for-byte exact.

        V2 overrides this hook with its indexed immutable-identity replay.  The
        base builder must retain ``FINAL`` because it has no equivalent replay
        proof of latest physical span state.
        """

        return "spans AS s FINAL"

    @staticmethod
    def _qualify_span_expression(expression: str, alias: str) -> str:
        """Qualify known spans columns without touching SQL string literals."""

        columns = (
            "trace_session_id",
            "prompt_version_id",
            "completion_tokens",
            "prompt_label_id",
            "observation_type",
            "parent_span_id",
            "end_user_id",
            "user_id_type",
            "prompt_tokens",
            "resource_attrs",
            "attrs_string",
            "service_name",
            "environment",
            "release",
            "span_attributes_raw",
            "span_attr_bool",
            "span_attr_num",
            "span_attr_str",
            "total_tokens",
            "project_id",
            "latency_ms",
            "start_time",
            "trace_id",
            "user_id",
            "provider",
            "status",
            "model",
            "cost",
            "tags",
            "id",
        )
        pieces = re.split(r"('(?:''|[^'])*')", expression)
        for piece_index in range(0, len(pieces), 2):
            sql = pieces[piece_index]
            for column in columns:
                sql = re.sub(
                    rf"(?<!\.)(?<!\w){column}(?!\w)",
                    f"{alias}.{column}",
                    sql,
                )
            pieces[piece_index] = sql
        return "".join(pieces)

    def _system_metric_expression(
        self, metric_name: str, alias: str | None = None
    ) -> str:
        if (
            self._direct_end_users_available
            and metric_name in self._DIRECT_USER_METRIC_EXPRESSIONS
        ):
            expression = self._DIRECT_USER_METRIC_EXPRESSIONS[metric_name]
        else:
            expression = SYSTEM_METRICS[metric_name][1]
        if alias:
            return self._qualify_span_expression(expression, alias)
        return expression

    def _system_metric_presence_predicate(
        self,
        metric_name: str,
        expression: str,
        op: str,
        *,
        is_string: bool,
    ) -> str:
        """is_set / is_not_set on a system metric already resolved to SQL.

        Numeric metrics get a null test. On CH25 ``spans`` the latency, token
        and cost columns are non-Nullable ``DEFAULT 0``, so there the test is
        constant: every span is set and none is not set.
        """
        if metric_name == "environment":
            if op == "is_set":
                return f"({expression} != '' AND {expression} != 'default')"
            return f"({expression} = '' OR {expression} = 'default')"
        if is_string:
            return f"{expression} {FILTER_OPERATORS[op]}"
        return (
            build_null_test_predicate(expression, _PRESENCE_FILTER_OP_ALIAS[op])
            or "0 = 1"
        )

    def _breakdown_column_expression(self, breakdown_name: str) -> str | None:
        if (
            self._direct_end_users_available
            and breakdown_name in self._DIRECT_USER_BREAKDOWN_EXPRESSIONS
        ):
            return self._DIRECT_USER_BREAKDOWN_EXPRESSIONS[breakdown_name]
        return self._BREAKDOWN_COL_MAP.get(breakdown_name)

    def _string_filter_column_expression(self, filter_name: str) -> str | None:
        if self._direct_end_users_available and filter_name == "user_count":
            return self._DIRECT_USER_METRIC_EXPRESSIONS["user_count"]
        if (
            self._direct_end_users_available
            and filter_name in self._DIRECT_USER_BREAKDOWN_EXPRESSIONS
        ):
            return self._DIRECT_USER_BREAKDOWN_EXPRESSIONS[filter_name]
        return self._STRING_FILTER_COL.get(filter_name)

    def _group_by_row_bound(self) -> int:
        group_by = self.group_by
        if not group_by:
            raise InvalidMetricCombinationError("Group by is not configured.")
        start, end = self.parse_time_range()
        if end <= start or end - start > timedelta(days=366):
            raise InvalidMetricCombinationError(
                "Group by requires a time window of at most 366 days."
            )
        seconds = {
            "minute": 60,
            "hour": 3600,
            "day": 86400,
            "week": 604800,
            "month": 2419200,
        }
        # A conservative upper bound includes both partial endpoint buckets.
        buckets = (
            math.ceil((end - start).total_seconds() / seconds[self.granularity]) + 2
        )
        row_bound = (buckets + int(self.include_period_aggregate)) * (
            int(group_by["limit"]) + 1
        )
        max_result_rows = int(
            getattr(settings, "DASHBOARD_TRACE_READ_MAX_RESULT_ROWS", 10_000)
        )
        if row_bound > min(10000, max_result_rows):
            raise InvalidMetricCombinationError(
                "Choose a shorter time window or a coarser interval for Group by."
            )
        return row_bound

    def _build_group_by_query(
        self,
        *,
        source: str,
        bucket_fn: str,
        dimension: str,
        metric_value: str,
        aggregate: str,
        predicates: list[str],
        params: dict[Any, Any],
    ) -> tuple[str, dict[Any, Any]]:
        from tracer.services.dashboard_group_by import grouped_span_sql

        group_by = self.group_by
        if not group_by:
            raise InvalidMetricCombinationError("Group by is not configured.")
        if not self.organization_id or not self.workspace_id:
            raise InvalidMetricCombinationError(
                "Group by requires an authorized workspace scope."
            )
        sql, bound_params = grouped_span_sql(
            source=source,
            bucket=f"{bucket_fn}(start_time)",
            dimension=dimension,
            metric_value=metric_value,
            aggregate=aggregate,
            predicates=predicates,
            params=params,
            limit=int(group_by["limit"]),
            max_rows=self._group_by_row_bound(),
            include_period_aggregate=self.include_period_aggregate,
        )
        return str(sql), dict(bound_params)

    # ------------------------------------------------------------------
    # System metric
    # ------------------------------------------------------------------

    def _build_system_metric_query(
        self,
        metric_name: str,
        aggregation: str,
        bucket_fn: str,
        per_metric_filters: list[dict],
        params: dict,
    ) -> tuple[str, dict]:
        # Normalize: saved widgets may have capitalized names (e.g. "Latency")
        metric_name = metric_name.lower() if metric_name else metric_name

        # Trace metrics read spans directly. A rollup is an independently
        # refreshed aggregate and cannot establish latest physical span state,
        # which is why `_read_dashboard_rollup_fast_path` already declines the
        # hourly rollup for this metric class (views/dashboard.py).
        if metric_name not in SYSTEM_METRICS:
            # Fallback: treat unknown system metrics as custom span attributes
            # (handles widgets saved with wrong type, e.g. span attribute saved as system_metric)
            logger.warning(
                "Unknown system metric '%s', treating as custom attribute",
                metric_name,
            )
            return self._build_custom_attr_query(
                {"attribute_key": metric_name, "attribute_type": "number"},
                aggregation,
                bucket_fn,
                per_metric_filters,
                params,
            )
        col_expr = self._system_metric_expression(metric_name)
        # Identifier metrics should count unique identities, not raw span rows.
        if metric_name in _COUNT_DISTINCT_METRICS and aggregation != "count_distinct":
            aggregation = "count_distinct"
        agg_expr = AGGREGATIONS.get(aggregation, "avg({col})").format(col=col_expr)

        # 0/1 indicator metrics → rescale averaging aggs to percent.
        if metric_name in _RATE_INDICATOR_METRICS:
            agg_expr = rescale_rate_to_percent(agg_expr, aggregation)

        select_parts = [self._time_bucket_select(bucket_fn, "start_time")]
        group_parts = ["time_bucket"]
        order_parts = ["time_bucket"]

        select_parts.append(f"{agg_expr} AS value")

        where_clauses, params = self._build_where_clauses(
            "spans", "start_time", per_metric_filters, params
        )
        if metric_name == "latency":
            where_clauses.append("(parent_span_id IS NULL OR parent_span_id = '')")
        elif metric_name in _NULL_ABSENT_METRICS:
            # count() ignores its operand: restrict the population to spans
            # that carry a value, including zero.
            where_clauses.append(f"isNotNull({col_expr})")

        spans_flat = self._spans_source(
            metric_name, per_metric_filters, "spans", params=params
        )
        spans_joined = self._spans_source(
            metric_name, per_metric_filters, "s", params=params
        )

        bd_infos = self._resolve_all_breakdowns(params, spans_source=spans_joined)
        has_annotation_bd = any(b["type"] == "annotation" for b in bd_infos)
        presence_filter_inputs = self.global_filters + per_metric_filters
        flat_presence_predicates = self._build_presence_filter_predicates(
            presence_filter_inputs,
            outer_project_expr="spans.project_id",
            outer_trace_expr="spans.trace_id",
            params=params,
        )
        # A custom-attribute breakdown has values only on rows that carry the
        # selected Map key. Without this predicate ClickHouse must materialize
        # the complete Map value column for every span in the window, and rows
        # without the key become a misleading default empty/zero bucket. The
        # key predicate is also the expression covered by the deployed Map-key
        # bloom indexes.
        where_clauses.extend(
            b["presence_predicate"] for b in bd_infos if b.get("presence_predicate")
        )
        # Only these row predicates belong to the outer spans query. Nested
        # membership queries own their aliases and must not be prefix-rewritten.
        if has_annotation_bd:
            where_clauses = [_prefix_spans_columns(c) for c in where_clauses]
        subquery_clauses, subquery_params = self._build_subquery_filters(
            self.global_filters + per_metric_filters,
            params,
            "s_",
            project_id_expr="s.project_id" if has_annotation_bd else "project_id",
            trace_id_expr="s.trace_id" if has_annotation_bd else "trace_id",
        )
        params.update(subquery_params)
        all_where = [*where_clauses, *subquery_clauses]

        if self.group_by:
            if len(bd_infos) != 1 or has_annotation_bd:
                raise InvalidMetricCombinationError(
                    "Group by requires one scalar attribute or tag."
                )
            grouped_aggregate = AGGREGATIONS.get(aggregation, "avg({col})").format(
                col="group_metric_value"
            )
            if metric_name in _RATE_INDICATOR_METRICS:
                grouped_aggregate = rescale_rate_to_percent(
                    grouped_aggregate, aggregation
                )
            dimension = str(bd_infos[0]["expr"])
            if self.group_by["type"] == "tag":
                dimension = (
                    "arrayJoin(arrayDistinct(JSONExtract(tags, 'Array(String)')))"
                )
            return self._build_group_by_query(
                source=spans_flat,
                bucket_fn=bucket_fn,
                dimension=dimension,
                metric_value=col_expr,
                aggregate=grouped_aggregate,
                predicates=[*all_where, *flat_presence_predicates],
                params=params,
            )

        if bd_infos:
            bd_exprs = []
            join_clauses = []
            for b in bd_infos:
                bd_exprs.append(b["expr"])
                if b["join"]:
                    join_clauses.append(b["join"])

            if len(bd_exprs) == 1:
                bd_select = f"{bd_exprs[0]} AS breakdown_value"
            else:
                parts = ", ' / ', ".join(f"toString({e})" for e in bd_exprs)
                bd_select = f"concat({parts}) AS breakdown_value"

            if has_annotation_bd:
                agg_with_alias = self._qualify_span_expression(agg_expr, "s")
                joined_presence_predicates = self._build_presence_filter_predicates(
                    presence_filter_inputs,
                    outer_project_expr="s.project_id",
                    outer_trace_expr="s.trace_id",
                    params=params,
                )
                where_str = " AND ".join(
                    [
                        *all_where,
                        *joined_presence_predicates,
                        *(
                            b["row_predicate"]
                            for b in bd_infos
                            if b.get("row_predicate")
                        ),
                    ]
                )
                join_str = "\n".join(join_clauses)
                query = (
                    f"SELECT {self._time_bucket_select(bucket_fn, 's.start_time')},\n"
                    f"       {bd_select},\n"
                    f"       {agg_with_alias} AS value\n"
                    f"FROM {spans_joined}\n"
                    f"{join_str}\n"
                    f"WHERE {where_str}\n"
                    f"{self._group_by(['time_bucket', 'breakdown_value'])}\n"
                    f"ORDER BY time_bucket, breakdown_value"
                )
            else:
                flat_where = [*all_where, *flat_presence_predicates]
                select_parts_with_bd = [
                    self._time_bucket_select(bucket_fn, "start_time"),
                    bd_select,
                    f"{agg_expr} AS value",
                ]
                query = (
                    f"SELECT {', '.join(select_parts_with_bd)}\n"
                    f"FROM {spans_flat}\n"
                    f"WHERE {' AND '.join(flat_where)}\n"
                    f"{self._group_by(['time_bucket', 'breakdown_value'])}\n"
                    f"ORDER BY time_bucket, breakdown_value"
                )
        else:
            flat_where = [*all_where, *flat_presence_predicates]
            query = (
                f"SELECT {', '.join(select_parts)}\n"
                f"FROM {spans_flat}\n"
                f"WHERE {' AND '.join(flat_where)}\n"
                f"{self._group_by(group_parts)}\n"
                f"ORDER BY {', '.join(order_parts)}"
            )
        return query, params

    # ------------------------------------------------------------------
    # Eval metric
    # ------------------------------------------------------------------

    @staticmethod
    def _eval_primary_source(
        scope_column: str,
        bucket_fn: str,
        *,
        cross_eval: bool,
        presence_type: str | None = None,
    ) -> str:
        key = _USAGE_EVAL_STORAGE_KEY
        if scope_column == "workspace_id":
            # Workspace membership can change within a storage key.
            witnesses = _usage_eval_request_slice(scope_column, "usage_main_witness")
            version_source = f"""
                FROM usage_apicalllog AS usage_main_scan
                PREWHERE ({key}) IN (SELECT {key} {witnesses})
            """
        else:
            # Organization, template and creation time are storage-key fields.
            version_source = _usage_eval_request_slice(scope_column, "usage_main_scan")
        candidates = None
        if cross_eval:
            # Include unstamped primaries: they still participate in the main
            # election even though only a recorded project can join a companion.
            candidates = f"""
                SELECT toUUIDOrZero(usage_target.eval_trace_id)
                {_usage_eval_request_slice(scope_column, "usage_target")}
                WHERE usage_target.eval_trace_id != ''
            """
        # Resolve physical versions before applying live/status predicates.
        # Use the visible owner only to collapse reruns. Keep the winner's stamp.
        return f"""(
            SELECT usage_main_latest.*
            FROM (
                SELECT {_usage_eval_latest_projection("usage_main_scan", presence_type=presence_type)}
                {version_source}
                ORDER BY usage_main_scan._peerdb_version DESC
                LIMIT 1 BY {key}
            ) AS usage_main_latest
            LEFT JOIN ({_visible_trace_keys(candidates)}) AS visible_trace
              ON visible_trace.recorded_project_id = usage_main_latest.eval_project_id
             AND visible_trace.trace_id = toUUIDOrZero(usage_main_latest.eval_trace_id)
            WHERE {_usage_eval_scope(scope_column, "usage_main_latest")}
              AND usage_main_latest._peerdb_is_deleted = 0
              AND usage_main_latest.deleted = 0
              AND usage_main_latest.status = 'success'
              AND (usage_main_latest.eval_trace_id = ''
                   OR ifNull(visible_trace.matched, 0) = 1)
            ORDER BY usage_main_latest.created_at DESC, usage_main_latest.id DESC
            LIMIT 1 BY {bucket_fn}(usage_main_latest.created_at),
                visible_trace.owner_project_id, if(
                    usage_main_latest.eval_trace_id = '',
                    concat('row:', toString(usage_main_latest.id)),
                    concat('trace:', usage_main_latest.eval_trace_id)
                )
        )"""

    def _cross_eval_bucket_join(
        self,
        alias: str,
        param_key: str,
        bucket_fn: str,
        scope_column: str,
        *,
        presence_type: str | None = None,
    ) -> str:
        unit = self.granularity if self.granularity in GRANULARITY_TO_CH else "day"
        interval = f"INTERVAL 1 {unit.upper()}"
        scan = f"usage_cross_{alias}_scan"
        latest = f"usage_cross_{alias}_latest"
        # The targets are the elected primary rows, read once as the scalar
        # companion_target_rows. Every companion and each of its reads takes
        # them from that constant, so none repeats the primary election.
        targets = """
            SELECT tupleElement(target_row, 1) AS target_project,
                   tupleElement(target_row, 2) AS target_trace,
                   tupleElement(target_row, 3) AS target_bucket
            FROM (SELECT arrayJoin(companion_target_rows) AS target_row)
        """
        # The trace is mutable. Use its physical witnesses to find storage keys,
        # then elect from every version of those keys before checking the stamp.
        key = _USAGE_EVAL_STORAGE_KEY
        candidate_keys = f"""
            SELECT {key} FROM usage_apicalllog AS usage_witness
            PREWHERE {_usage_eval_scope(scope_column, "usage_witness")}
              AND source_id = %({param_key})s
              AND created_at >=
                  {bucket_fn}(toDateTime64(%(start_date)s, 6)) - INTERVAL 1 DAY
              AND created_at < {bucket_fn}(
                  toDateTime64(%(end_date)s, 6) - INTERVAL 1 MICROSECOND
              ) + {interval} + INTERVAL 1 DAY
              AND eval_trace_id IN (SELECT target_trace FROM companion_targets)
        """
        visible = _visible_trace_keys(
            "SELECT toUUIDOrZero(target_trace) FROM companion_targets"
        )
        presence_field = f", {latest}.eval_output_present" if presence_type else ""
        selected_presence = (
            "selected_result.4 AS eval_output_present," if presence_type else ""
        )
        attempts = f"""
            SELECT {latest}_visible.owner_project_id AS owner_project,
                   {latest}.eval_trace_id AS companion_trace,
                   {latest}.created_at AS completed_at, {latest}.id AS attempt_id,
                   tuple({latest}.eval_project_id, {latest}.eval_score,
                         {latest}.eval_output_str{presence_field}) AS result
            FROM (
                SELECT {_usage_eval_latest_projection(scan, presence_type=presence_type)}
                FROM usage_apicalllog AS {scan}
                PREWHERE ({key}) IN ({candidate_keys})
                ORDER BY {scan}._peerdb_version DESC
                LIMIT 1 BY {key}
            ) AS {latest}
            INNER JOIN ({visible}) AS {latest}_visible
              ON {latest}_visible.recorded_project_id = {latest}.eval_project_id
             AND {latest}_visible.trace_id = toUUIDOrZero({latest}.eval_trace_id)
            WHERE {_usage_eval_scope(scope_column, latest)}
              AND {latest}._peerdb_is_deleted = 0 AND {latest}.deleted = 0
              AND {latest}.status = 'success' AND {latest}.eval_trace_id != ''
        """

        # Both window boundaries align to this grain. Probe the same reduced
        # timeline twice per target, preferring the unpadded window's winner.
        grain = bucket_fn if unit in ("minute", "hour") else "toStartOfDay"
        return f"""LEFT JOIN (
            WITH companion_targets AS ({targets})
            SELECT probe.target_trace AS eval_trace_id,
                   probe.target_bucket AS match_bucket,
                   argMin(timeline.winner, probe.pad_days) AS selected_result,
                   selected_result.1 AS eval_project_id,
                   selected_result.2 AS eval_score,
                   selected_result.3 AS eval_output_str, {selected_presence}
                   toUInt8(1) AS eval_matched
            FROM (
                SELECT target_project, target_trace, target_bucket, pad_days,
                       toDateTime(target_bucket) - toIntervalDay(pad_days) AS lo,
                       toDateTime(target_bucket) + {interval}
                           + toIntervalDay(pad_days) AS hi
                FROM companion_targets ARRAY JOIN [0, 1] AS pad_days
            ) AS probe
            ASOF INNER JOIN (
                SELECT owner_project, companion_trace,
                       toDateTime({grain}(completed_at)) AS bucket,
                       argMax(result, tuple(completed_at, attempt_id)) AS winner
                FROM ({attempts})
                GROUP BY owner_project, companion_trace, bucket
            ) AS timeline
              ON probe.target_project = timeline.owner_project
             AND probe.target_trace = timeline.companion_trace
             AND probe.hi > timeline.bucket
            WHERE timeline.bucket >= probe.lo
            GROUP BY probe.target_project, probe.target_trace, probe.target_bucket
            HAVING selected_result.1 != toUUID('{NIL_UUID}')
        ) AS {alias} ON {alias}.eval_project_id = e.eval_project_id
             AND {alias}.eval_trace_id = e.eval_trace_id
             AND {alias}.match_bucket = {bucket_fn}(e.created_at)"""

    @staticmethod
    def _eval_root_witnesses(usage_trace_candidates: str, columns: str) -> str:
        # Both storage keys and remap IDs can be discovered on physical roots.
        # This trace-scoped read can use the bloom index without FINAL.
        return f"""
            WITH eval_targets AS ({usage_trace_candidates})
            SELECT {columns} FROM spans AS physical
            PREWHERE physical.project_id IN %(project_ids)s
              AND physical.trace_id IN (SELECT eval_trace_id FROM eval_targets)
            WHERE ifNull(physical.parent_span_id, '') = ''
              AND (physical.project_id, physical.trace_id) IN (
                  SELECT eval_project_id, eval_trace_id FROM eval_targets
              )
        """

    def _eval_root_rows(
        self, usage_trace_candidates: str, per_metric_filters: list[dict]
    ) -> str:
        key = self._eval_span_storage_key
        keys = self._eval_root_witnesses(usage_trace_candidates, f"DISTINCT {key}")
        return f"""
            SELECT * FROM spans AS s FINAL
            PREWHERE s.project_id IN %(project_ids)s AND ({key}) IN ({keys})
            WHERE ifNull(s.parent_span_id, '') = '' AND s._peerdb_is_deleted = 0
            ORDER BY s.start_time, s.id, {self._eval_root_tiebreaker}
            LIMIT 1 BY s.project_id, s.trace_id
        """

    def _eval_filter_output_type(self, item: dict, template_id: str) -> str:
        """Resolve canonical leaves from the template, keeping legacy defaults."""
        output_type = item.get("output_type")
        if not output_type and _leaf_carries_canonical_filter(item):
            output_type = resolve_eval_filter_metadata(
                template_id, self.project_ids
            ).output_type
        resolved = str(output_type or "SCORE").upper()
        if resolved not in ("SCORE", "PASS_FAIL", "CHOICE", "CHOICES"):
            raise InvalidMetricCombinationError(
                f"Unsupported eval filter output type: {resolved}"
            )
        return resolved

    def _build_eval_metric_query(
        self,
        metric: dict,
        aggregation: str,
        bucket_fn: str,
        per_metric_filters: list[dict],
        params: dict,
    ) -> tuple[str, dict]:
        """Build eval metric query against usage_apicalllog (central eval table).

        All eval executions (tracer, dataset, simulation, SDK, playground) write
        to APICallLog with source_id = eval_template_id. The score is stored in
        the JSON ``config`` field as ``config.output.output``.

        The eval table acts as a **hub** — breakdowns and filters from any
        connected source (traces, datasets, simulations, other evals) are
        resolved by dynamically JOINing the relevant tables via keys in the
        config JSON (trace_id, dataset_id, etc.).
        """
        # Accept both config_id (legacy) and name (new) as the template identifier
        eval_template_id = metric.get("config_id") or metric.get("name", "")
        output_type = (metric.get("output_type") or "SCORE").upper()

        eval_template_id = self._resolve_eval_template_identity(
            metric, eval_template_id
        )

        params["eval_template_id"] = eval_template_id
        params["organization_id"] = self.organization_id
        params["workspace_id"] = self.workspace_id

        _output_str_lower = "lower(e.eval_output_str)"
        _truthy = sql_str_set(EVAL_TRUTHY_OUTPUTS)
        _falsy = sql_str_set(EVAL_FALSY_OUTPUTS)
        _is_pass = eval_pass_expr("e.eval_score", "e.eval_output_str")
        _is_fail = eval_fail_expr("e.eval_score", "e.eval_output_str")
        _unified_score = f"if({_is_pass}, 1.0, e.eval_score)"

        _EVAL_AGGREGATIONS: dict[str, str] = {
            "pass_rate": f"countIf({_is_pass}) / nullIf(count(), 0)",
            "fail_rate": f"countIf({_is_fail}) / nullIf(count(), 0)",
            "pass_count": f"countIf({_is_pass})",
            "fail_count": f"countIf({_is_fail})",
            "true_rate": f"countIf({_is_pass}) / nullIf(count(), 0)",
        }

        if output_type in ("CHOICE", "CHOICES"):
            agg_expr = (
                "uniqExactIf(e.eval_output_str, e.eval_output_str != '')"
                if aggregation == "count_distinct"
                else "count()"
            )
        elif aggregation in _EVAL_AGGREGATIONS:
            agg_expr = _EVAL_AGGREGATIONS[aggregation]
        else:
            if output_type == "PASS_FAIL":
                col_expr = _unified_score
            else:
                # Templates with no output_type still emit pass/fail strings,
                # bare numbers, or a structured object carrying a score.
                _has_number = (
                    f"match(e.eval_output_str, '{EVAL_NUMERIC_OUTPUT_PATTERN}') "
                    f"OR {eval_has_structured_score('e.eval_output_str')}"
                )
                col_expr = (
                    "if(e.eval_output_str = '', NULL, "
                    f"if({_output_str_lower} IN {_truthy}, 1.0, "
                    f"if({_output_str_lower} IN {_falsy}, 0.0, "
                    f"if({_has_number}, e.eval_score, NULL))))"
                )
            agg_expr = AGGREGATIONS.get(aggregation, "avg({col})").format(col=col_expr)

        # No whole-window row: evals are elected once per bucket (LIMIT 1 BY
        # bucket), so a grouping set over them is not the window value.
        # TODO: elect evals over the whole window to publish aggregate_value.
        select_parts = [f"{bucket_fn}(e.created_at) AS time_bucket"]
        group_parts = ["time_bucket"]
        order_parts = ["time_bucket"]
        select_parts.append(f"{agg_expr} AS value")

        # Scope to workspace when available, otherwise org
        scope_column = "workspace_id" if self.workspace_id else "organization_id"
        _scope_filter = _usage_eval_scope(scope_column, "e")
        _dataset_scope = f"{scope_column} = toUUID(%({scope_column})s)"

        where_parts = [
            _scope_filter,
            "e._peerdb_is_deleted = 0",
            "e.deleted = 0",
            "e.status = 'success'",
            "e.source_id = %(eval_template_id)s",
            "e.created_at >= %(start_date)s",
            "e.created_at < %(end_date)s",
        ]

        joins = []
        need_spans_join = False
        companion_aliases: dict[str, str] = {}
        presence_types: dict[str, str] = {}

        _trace_id_expr = "e.eval_trace_id"

        bd_exprs = []
        for bd_idx, bd in enumerate(self.breakdowns):
            raw_bd_name = bd.get("name") or bd.get("id") or ""
            bd_name = raw_bd_name.lower()
            bd_type = bd.get("type", "system_metric")

            if bd_type == "custom_attribute":
                need_spans_join = True
                key_param = f"_ev_bd_attr_key_{bd_idx}"
                params[key_param] = _validate_attribute_key(raw_bd_name)
                attr_expr = f"s.span_attr_str[%({key_param})s]"
                bd_expr = f"if({attr_expr} != '', {attr_expr}, '(not set)')"

            elif bd_name in EVAL_SOURCE_DIMENSIONS:
                bd_expr = "if(e.source = '', '(not set)', e.source)"

            elif bd_name == EVAL_DATASET_DIMENSION:
                bd_expr = (
                    "if(e.eval_dataset_id != '', e.eval_dataset_id, "
                    + _eval_source_bucket_expr(exclude="dataset")
                    + ")"
                )

            elif bd_name == "project":
                bd_expr = (
                    f"if({_trace_id_expr} != '', "
                    f"if(e.eval_project_id = toUUID('{NIL_UUID}'), '(not set)', "
                    "toString(e.eval_project_id)), "
                    + _eval_source_bucket_expr(exclude="project")
                    + ")"
                )
            elif bd_type == "system_metric" and bd_name == "user":
                need_spans_join = True
                if "ifNull(s.span_matched, 0) = 1" not in where_parts:
                    where_parts.append("ifNull(s.span_matched, 0) = 1")
                user_predicate = _prefix_spans_columns(_NON_EMPTY_END_USER_PREDICATE)
                if user_predicate not in where_parts:
                    where_parts.append(user_predicate)
                raw_user_expr = (
                    self._breakdown_column_expression("user")
                    or SYSTEM_METRICS["user"][1]
                )
                span_expr = self._qualify_span_expression(raw_user_expr, "s")
                bd_expr = f"toString({span_expr})"

            elif bd_name in SYSTEM_METRICS:
                need_spans_join = True
                # The tag map entry is an arrayJoin, which would fan out eval rows.
                label_expr = (
                    None
                    if bd_name == "tag"
                    else self._breakdown_column_expression(bd_name)
                )
                span_expr = (
                    self._qualify_span_expression(label_expr, "s")
                    if label_expr is not None
                    else self._system_metric_expression(bd_name, alias="s")
                )
                bd_expr = f"if(ifNull(s.trace_id, '') = '', '(not set)', toString({span_expr}))"

            elif bd_type == "eval_metric":
                ev_tid = bd.get("config_id") or bd.get("label_id") or bd_name
                ev_tid = self._resolve_eval_template_identity(bd, ev_tid)
                bd_output_type = (
                    bd.get("output_type") or bd.get("outputType") or ""
                ).upper()

                if ev_tid == eval_template_id:
                    if bd_output_type == "PASS_FAIL":
                        bd_expr = eval_pass_fail_label_expr(
                            "e.eval_score", "e.eval_output_str"
                        )
                    elif bd_output_type in ("CHOICE", "CHOICES"):
                        bd_expr = eval_choice_label_expr("e.eval_output_str")
                    else:
                        bd_expr = (
                            "if(e.eval_score = 0, '(not set)', "
                            "toString(round(e.eval_score * 100)))"
                        )
                else:
                    ev_alias = companion_aliases.setdefault(ev_tid, f"ev_bd{bd_idx}")
                    not_matched = f"ifNull({ev_alias}.eval_matched, 0) = 0"
                    if bd_output_type == "PASS_FAIL":
                        label_expr = eval_pass_fail_label_expr(
                            f"{ev_alias}.eval_score", f"{ev_alias}.eval_output_str"
                        )
                        bd_expr = f"if({not_matched}, '(not set)', {label_expr})"
                    elif bd_output_type in ("CHOICE", "CHOICES"):
                        label_expr = eval_choice_label_expr(
                            f"{ev_alias}.eval_output_str"
                        )
                        bd_expr = (
                            f"if({not_matched} OR "
                            f"{ev_alias}.eval_output_str = '', '(not set)', "
                            f"{label_expr})"
                        )
                    else:
                        bd_expr = (
                            f"if({not_matched}, '(not set)', "
                            f"toString(round({ev_alias}.eval_score * 100)))"
                        )

            elif bd_type == "system_metric":
                self._reject_unknown_cataloged_system_dimension(
                    bd,
                    bd_name,
                    role="breakdown",
                )
                bd_expr = "'(not set)'"

            else:
                bd_expr = "'(not set)'"

            bd_exprs.append(bd_expr)

        if bd_exprs:
            if len(bd_exprs) == 1:
                bd_select = f"{bd_exprs[0]} AS breakdown_value"
            else:
                parts = ", ' / ', ".join(f"toString({expr})" for expr in bd_exprs)
                bd_select = f"concat({parts}) AS breakdown_value"
            select_parts.append(bd_select)
            group_parts.append("breakdown_value")
            order_parts.append("breakdown_value")

        # --- Resolve filters (from any source) ---
        filter_on_span = False
        for i, f in enumerate(per_metric_filters + self.global_filters):
            f_type = f.get("metric_type") or f.get("type", "")
            f_name = f.get("metric_name") or f.get("name") or f.get("id", "")
            op = f.get("operator", "")
            val = f.get("value")

            # Canonical span-attribute filters carry their original type and
            # operation. Compile them before the legacy operator lookup so
            # boolean, array, map, null, and typed containment filters retain
            # the same semantics as trace/span listing APIs.
            canonical_filter = f.get("canonical_filter")
            if f_type == "custom_attribute" and isinstance(canonical_filter, dict):
                filter_on_span = True
                predicate, predicate_params = compile_span_attribute_row_predicate(
                    canonical_filter,
                    index=i,
                    project_ids=self.project_ids,
                )
                where_parts.append(predicate)
                params.update(predicate_params)
                continue

            if self._is_presence_filter(f):
                where_parts.extend(
                    self._build_presence_filter_predicates(
                        [f],
                        outer_project_expr="e.eval_project_id",
                        outer_trace_expr="e.eval_trace_id",
                        params=params,
                    )
                )
                continue

            if f_type == "annotation_metric":
                clauses, bindings = self._build_subquery_filters(
                    [{**f, "metric_type": f_type, "metric_name": f_name}],
                    params,
                    f"eval_ann_{i}_",
                    project_id_expr="e.eval_project_id",
                    trace_id_expr="e.eval_trace_id",
                )
                where_parts.extend(clauses)
                params.update(bindings)
                continue

            if (
                f_type == "system_metric"
                and f_name.lower() == "tags"
                and f.get("source", "traces") in ("traces", "", "all", "both")
            ):
                filter_on_span = True
                where_parts.append(
                    self._build_tags_filter_predicate(
                        f,
                        param_prefix=f"_evf_{i}_tags",
                        index=i,
                        params=params,
                        alias="s",
                    )
                )
                continue

            is_range = op in ("between", "not_between")
            op = {"is_null": "is_not_set", "is_not_null": "is_set"}.get(op, op)
            is_presence = op in ("is_set", "is_not_set")
            op_symbol = _get_operator_symbol(op)
            if not op_symbol and not is_range and not is_presence:
                raise InvalidMetricCombinationError(
                    f"Unsupported eval dashboard filter operation: {op}"
                )
            if is_presence and not (
                f_type == "eval_metric"
                or (f_type == "system_metric" and f_name.lower() in SYSTEM_METRICS)
            ):
                # Legacy no-value span filters have no scalar operand. The
                # canonical attribute and presence adapters ran above.
                continue

            val_key = f"_evf_{i}_val"

            if f_type == "system_metric" and f_name.lower() in SYSTEM_METRICS:
                metric_key = f_name.lower()
                string_expression = self._string_filter_column_expression(metric_key)
                span_expr = (
                    self._qualify_span_expression(string_expression, alias="s")
                    if string_expression is not None
                    else self._system_metric_expression(metric_key, alias="s")
                )
                if is_presence:
                    filter_on_span = True
                    where_parts.append(
                        self._system_metric_presence_predicate(
                            metric_key,
                            span_expr,
                            op,
                            is_string=string_expression is not None,
                        )
                    )
                elif is_range:
                    filter_on_span = True
                    lo_key = f"_evf_{i}_lo"
                    hi_key = f"_evf_{i}_hi"
                    params[lo_key], params[hi_key] = _eval_range_bounds(
                        f, val, numeric=string_expression is None
                    )
                    negation = "NOT " if op == "not_between" else ""
                    where_parts.append(
                        f"{span_expr} {negation}BETWEEN %({lo_key})s AND %({hi_key})s"
                    )
                else:
                    filter_on_span = True
                    where_parts.append(f"{span_expr} {op_symbol} %({val_key})s")
                    params[val_key] = (
                        _coerce_string_filter_value(val, op)
                        if string_expression is not None
                        else _coerce_filter_value(val, op)
                    )

            elif f_type == "system_metric" and f_name.lower() in EVAL_SOURCE_DIMENSIONS:
                if is_range:
                    raise InvalidMetricCombinationError(
                        f"Unsupported eval dashboard filter operation: {op}"
                    )
                where_parts.append(f"e.source {op_symbol} %({val_key})s")
                params[val_key] = _coerce_string_filter_value(val, op)

            elif f_type == "system_metric" and f_name.lower() == EVAL_DATASET_DIMENSION:
                if is_range:
                    raise InvalidMetricCombinationError(
                        f"Unsupported eval dashboard filter operation: {op}"
                    )
                positive_op = _NEGATED_TO_POSITIVE_OPERATORS.get(op, op)
                membership = "IN" if positive_op == op else "NOT IN"
                # Deleted datasets stay matchable: their eval rows outlive them.
                where_parts.append(
                    f"e.eval_dataset_id {membership} ("
                    "SELECT toString(id) FROM model_hub_dataset FINAL "
                    f"WHERE {_dataset_scope} "
                    f"AND name {_get_operator_symbol(positive_op)} %({val_key})s)"
                )
                params[val_key] = _coerce_string_filter_value(val, positive_op)

            elif f_type == "system_metric":
                self._reject_unknown_cataloged_system_dimension(
                    f,
                    f_name,
                    role="filter",
                )

            elif f_type == "eval_metric":
                ev_tid = self._resolve_eval_template_identity(f, f_name)
                f_out_type = self._eval_filter_output_type(f, ev_tid)
                ev_alias = "e"
                if ev_tid != eval_template_id:
                    ev_alias = companion_aliases.setdefault(ev_tid, f"ev_f{i}")
                    if op != "is_not_set":
                        where_parts.append(f"ifNull({ev_alias}.eval_matched, 0) = 1")

                if is_presence or f_out_type == "SCORE":
                    if presence_types.setdefault(ev_alias, f_out_type) != f_out_type:
                        raise InvalidMetricCombinationError(
                            "Conflicting output types for the same eval filter"
                        )
                    present = 0 if op == "is_not_set" else 1
                    where_parts.append(
                        f"ifNull({ev_alias}.eval_output_present, 0) = {present}"
                    )
                    if is_presence:
                        continue

                if is_range:
                    if f_out_type != "SCORE":
                        raise InvalidMetricCombinationError(
                            "Range filters require numeric eval output"
                        )
                    lo_key = f"_evf_{i}_lo"
                    hi_key = f"_evf_{i}_hi"
                    params[lo_key], params[hi_key] = _eval_range_bounds(
                        f, val, numeric=True
                    )
                    negation = "NOT " if op == "not_between" else ""
                    where_parts.append(
                        f"{ev_alias}.eval_score {negation}BETWEEN %({lo_key})s "
                        f"AND %({hi_key})s"
                    )
                    continue
                if f_out_type == "PASS_FAIL":
                    ev_col = eval_pass_fail_label_expr(
                        f"{ev_alias}.eval_score", f"{ev_alias}.eval_output_str"
                    )
                    params[val_key] = _coerce_pass_fail_filter_value(val, op)
                elif f_out_type in ("CHOICE", "CHOICES"):
                    ev_col = f"{ev_alias}.eval_output_str"
                    params[val_key] = _coerce_string_filter_value(val, op)
                else:
                    ev_col = f"{ev_alias}.eval_score"
                    params[val_key] = _coerce_numeric_filter_operand(
                        val, op, *_filter_leaf_identity(f)
                    )
                where_parts.append(f"{ev_col} {op_symbol} %({val_key})s")

            elif f_type == "custom_attribute":
                attr_type = f.get("attribute_type", "string")
                if attr_type == "number":
                    attr_map = "span_attr_num"
                elif attr_type == "boolean":
                    attr_map = "span_attr_bool"
                else:
                    attr_map = "span_attr_str"
                key_param = f"_evf_{i}_attr_key"
                filter_on_span = True
                params[key_param] = _validate_attribute_key(f_name)
                if attr_type == "number":
                    where_parts.append(f"mapContains(s.{attr_map}, %({key_param})s)")
                if is_range:
                    lo_key = f"_evf_{i}_lo"
                    hi_key = f"_evf_{i}_hi"
                    params[lo_key], params[hi_key] = _eval_range_bounds(
                        f, val, numeric=attr_type in ("number", "boolean")
                    )
                    negation = "NOT " if op == "not_between" else ""
                    where_parts.append(
                        f"s.{attr_map}[%({key_param})s] {negation}BETWEEN "
                        f"%({lo_key})s AND %({hi_key})s"
                    )
                else:
                    where_parts.append(
                        f"s.{attr_map}[%({key_param})s] {op_symbol} %({val_key})s"
                    )
                    params[val_key] = (
                        _coerce_string_filter_value(val, op)
                        if attr_type not in ("number", "boolean")
                        else _coerce_filter_value(val, op)
                    )

        if filter_on_span:
            where_parts.append("ifNull(s.span_matched, 0) = 1")
        if need_spans_join or filter_on_span:
            # The date range bounds eval executions, not the start of their roots.
            usage_trace_candidates = f"""
                SELECT DISTINCT
                    {_usage_eval_project_expr()} AS eval_project_id,
                    usage_trace_candidate.eval_trace_id
                {_usage_eval_request_slice(scope_column, "usage_trace_candidate")}
                WHERE usage_trace_candidate.eval_trace_id != ''
                  AND eval_project_id != toUUID('{NIL_UUID}')
            """
            roots = self._eval_root_rows(usage_trace_candidates, per_metric_filters)
            spans_joined = f"({roots}) AS s"
            if self._query_references_id(None, per_metric_filters):
                witnesses = self._eval_root_witnesses(
                    usage_trace_candidates, "end_user_id, trace_session_id"
                )
                resolve_user = self._query_references_user_dimension(
                    None, per_metric_filters
                )
                spans_joined = _resolved_spans_source(
                    "s",
                    include_end_user_dimension=(
                        self._direct_end_users_available and resolve_user
                    ),
                    resolve_end_user_id=resolve_user,
                    resolve_trace_session_id=self._query_references_session_dimension(
                        None, per_metric_filters
                    ),
                    eval_roots=roots,
                    candidate_source=f"({witnesses})",
                )
            spans_joined = self._maybe_wrap_spans_source_with_saved_tags(
                spans_joined,
                "s",
                metric_name=None,
                per_metric_filters=per_metric_filters,
            )
            bounded_spans_join = f"""(
                SELECT *, toUInt8(1) AS span_matched FROM {spans_joined}
            ) AS s"""
            joins.append(
                f"LEFT JOIN {bounded_spans_join} ON s.project_id = e.eval_project_id "
                f"AND s.trace_id = {_trace_id_expr}"
            )

        for ev_tid, ev_alias in companion_aliases.items():
            param_key = f"_{ev_alias}_tid"
            params[param_key] = ev_tid
            joins.append(
                self._cross_eval_bucket_join(
                    ev_alias,
                    param_key,
                    bucket_fn,
                    scope_column,
                    presence_type=presence_types.get(ev_alias),
                )
            )

        join_str = "\n".join(joins)
        eval_source = self._eval_primary_source(
            scope_column,
            bucket_fn,
            cross_eval=bool(companion_aliases),
            presence_type=presence_types.get("e"),
        )
        with_clause = ""
        if companion_aliases:
            # The chart streams its election. Only the companion targets are a
            # scalar, so the election runs twice however many companions
            # there are, and the one set held in memory is a deduplicated
            # list of narrow triples with no output text.
            with_clause = f"""WITH (
                SELECT groupUniqArray(tuple(
                    eval_project_id, eval_trace_id, {bucket_fn}(created_at)
                ))
                FROM {eval_source}
                WHERE eval_trace_id != ''
                  AND eval_project_id != toUUID('{NIL_UUID}')
            ) AS companion_target_rows
"""
        # Shared verbatim by both modes so their populations cannot drift.
        body = (
            f"FROM {eval_source} AS e\n{join_str}\nWHERE {' AND '.join(where_parts)}\n"
        )
        if self.config.get("query_mode") == DISTRIBUTION_QUERY_MODE:
            if (
                output_type not in ("SCORE", "NUMERIC")
                or aggregation != "count"
                or bd_exprs
            ):
                raise InvalidMetricCombinationError(
                    "Score distributions need one numeric eval, count, no breakdowns."
                )
            # Companion joins in the body read companion_target_rows.
            return with_clause + _eval_score_distribution_sql(col_expr, body), params

        query = (
            f"{with_clause}SELECT {', '.join(select_parts)}\n"
            f"{body}"
            f"GROUP BY {', '.join(group_parts)}\n"
            f"ORDER BY {', '.join(order_parts)}"
        )
        return query, params

    # ------------------------------------------------------------------
    # Annotation metric
    # ------------------------------------------------------------------

    def _build_annotation_metric_query(
        self,
        metric: dict,
        aggregation: str,
        bucket_fn: str,
        per_metric_filters: list[dict],
        params: dict,
    ) -> tuple[str, dict]:
        breakdown_error = annotation_breakdown_error([metric], self.breakdowns)
        legacy = self.config.get("legacy_annotation_compatibility", False)
        if breakdown_error and not legacy:
            raise InvalidMetricCombinationError(breakdown_error)
        if breakdown_error:
            logger.warning(
                "Saved annotation metric %s retains its ungrouped series: %s",
                metric.get("label_id") or metric.get("name"),
                breakdown_error,
            )
        if self.breakdowns and metric.get("source") in ("datasets", "simulation"):
            raise InvalidMetricCombinationError(
                "Annotation grouping in this builder requires the trace adapter."
            )
        # The metric "name" is the annotation label UUID
        label_id = metric.get("label_id") or metric.get("name", "")
        params["annotation_label_id"] = label_id

        # model_hub_score stores the value as a JSON string.
        # The extraction depends on annotation type:
        output_type = (
            metric.get("output_type") or metric.get("outputType") or ""
        ).lower()
        # If output_type missing, look it up from PG
        if not output_type and label_id:
            try:
                from model_hub.models.develop_annotations import AnnotationsLabels

                lbl = (
                    AnnotationsLabels.objects.filter(id=label_id)
                    .values_list("type", flat=True)
                    .first()
                )
                if lbl:
                    output_type = lbl.lower()
            except Exception:
                pass
        aggregation_error = text_annotation_aggregation_error(output_type, aggregation)
        if aggregation_error:
            if not legacy:
                raise InvalidMetricCombinationError(aggregation_error)
            logger.warning(
                "Saved text annotation %s retains count aggregation", label_id
            )
            self._legacy_annotation_aggregations[(label_id, aggregation)] = "count"
            aggregation = "count"
        if output_type in ("categorical", "choice"):
            # Categorical: count rows (each row = one annotation)
            agg_expr = "count()"
        elif output_type == "thumbs_up_down":
            # Stored as {"value": "up"|"down"|true|false} or bare true|false —
            # percentage of "up". Reuse the shared filter vote expression so
            # JSON-boolean votes count the same way as dashboard/trace filters.
            col_expr = thumbs_vote_sql_expr("a.value")
            agg_expr = (
                f"countIf({col_expr} = 'up') * 100.0 / "
                f"greatest(countIf({col_expr} IS NOT NULL), 1)"
            )
        elif output_type == "text":
            # Count counts Scores; Count Distinct counts their actual text,
            # not complete JSON payloads or annotation display names.
            col_expr = "JSONExtract(a.value, 'text', 'Nullable(String)')"
            agg_expr = AGGREGATIONS[aggregation].format(col=col_expr)
        else:
            # Numeric/star: aggregate the float value, skipping NULLs so
            # missing/non-numeric payloads don't pull averages toward 0.
            col_expr = annotation_numeric_value_expr(alias="a", nullable=True)
            agg_expr = AGGREGATIONS.get(aggregation, "avg({col})").format(col=col_expr)

        select_parts = [self._time_bucket_select(bucket_fn, "a.created_at")]
        group_parts = ["time_bucket"]
        order_parts = ["time_bucket"]
        select_parts.append(f"{agg_expr} AS value")

        if self.breakdowns and not breakdown_error:
            # Own-label grouping reads the same latest Score, never a second
            # Score join that could multiply independent annotation contexts.
            if output_type in ("categorical", "choice"):
                breakdown_expr = (
                    "arrayJoin(arrayDistinct("
                    "JSONExtract(a.value, 'selected', 'Array(String)')))"
                )
            elif output_type in ("text", "thumbs_up_down"):
                key = "text" if output_type == "text" else "value"
                breakdown_expr = (
                    f"ifNull(JSONExtract(a.value, '{key}', 'Nullable(String)'), "
                    "'(not set)')"
                )
            else:
                nullable_num = annotation_numeric_value_expr(alias="a", nullable=True)
                rounding = ", 1" if output_type in ("numeric", "star") else ""
                breakdown_expr = (
                    f"if({nullable_num} IS NULL, '(not set)', "
                    f"toString(round({nullable_num}{rounding})))"
                )
            select_parts.append(f"{breakdown_expr} AS breakdown_value")
            group_parts.append("breakdown_value")
            order_parts.append("breakdown_value")

        # model_hub_score has no reliable tracer.Project foreign key for every
        # historical row. V1 retains the deployed trace dictionary; direct-write
        # V2 resolves the finite label/time candidate set through latest-live
        # ``traces`` rows so the production read-only role needs no dictionary
        # privilege. Span-attached scores continue to scope through ``spans``.
        if self.organization_id:
            params["annotation_organization_id"] = self.organization_id

        annotation_candidate_scope = ""
        if self.organization_id:
            annotation_candidate_scope = (
                "annotation_trace_candidate.organization_id = "
                "toUUID(%(annotation_organization_id)s) AND "
            )
        annotation_trace_candidates = f"""
                SELECT DISTINCT
                    annotation_trace_candidate.trace_id AS trace_id
                FROM model_hub_score AS annotation_trace_candidate
                PREWHERE {annotation_candidate_scope}
                  annotation_trace_candidate.label_id =
                      toUUID(%(annotation_label_id)s)
                  AND annotation_trace_candidate.created_at >= %(start_date)s
                  AND annotation_trace_candidate.created_at < %(end_date)s
                WHERE annotation_trace_candidate.trace_id IS NOT NULL
            """

        stamp = nullable_score_project_expr("a.tracer_project_id")
        if self._direct_trace_project_scope_available:
            trace_projects = _visible_trace_keys(annotation_trace_candidates)
            trace_project_join = (
                f"LEFT JOIN ({trace_projects}) AS annotation_trace_project "
                "ON annotation_trace_project.trace_id = a.trace_id "
                "AND annotation_trace_project.recorded_project_id = "
                f"ifNull(a.tracer_project_id, toUUID('{NIL_UUID}'))"
            )
            trace_project_fallback = "annotation_trace_project.owner_project_id"
            trace_project_scope = "(a.trace_id IS NOT NULL AND ifNull(annotation_trace_project.matched, 0) = 1)"
        else:
            trace_project_join = ""
            trace_project_fallback = "dictGet('trace_dict', 'project_id', a.trace_id)"
            # A stamp supplies the owner, not proof that the trace exists.
            trace_project_scope = (
                "(a.trace_id IS NOT NULL AND dictHas('trace_dict', a.trace_id) "
                f"AND ifNull({stamp}, {trace_project_fallback}) IN %(project_ids)s)"
            )

        annotation_span_scope = ""
        if self.organization_id:
            annotation_span_scope = (
                "annotation_span_candidate.organization_id = "
                "toUUID(%(annotation_organization_id)s) AND "
            )
        annotation_span_candidates = f"""
            SELECT DISTINCT
                annotation_span_candidate.observation_span_id AS id
            FROM model_hub_score AS annotation_span_candidate
            PREWHERE {annotation_span_scope}
              annotation_span_candidate.label_id =
                  toUUID(%(annotation_label_id)s)
              AND annotation_span_candidate.created_at >= %(start_date)s
              AND annotation_span_candidate.created_at < %(end_date)s
            WHERE annotation_span_candidate.observation_span_id IS NOT NULL
              AND annotation_span_candidate.observation_span_id != ''
        """

        # Resolve observation-only score rows through a finite, project-scoped
        # latest-state span relation. The same bounded relation supplies the
        # subject trace ID used by dashboard filters, so observation-attached
        # annotations follow the same trace-filter semantics as trace-attached
        # rows without scanning every span in the project.
        annotation_span_projects = f"""
            SELECT
                annotation_span_latest.id AS id,
                tupleElement(annotation_span_latest.latest_state, 1) AS trace_id,
                tupleElement(annotation_span_latest.latest_state, 2) AS project_id
            FROM (
                SELECT
                    annotation_span_scan.id AS id,
                    uniqExact(
                        tuple(
                            annotation_span_scan.project_id,
                            annotation_span_scan.trace_id
                        )
                    ) AS identity_count,
                    argMax(
                        tuple(
                            annotation_span_scan.trace_id,
                            annotation_span_scan.project_id,
                            annotation_span_scan._peerdb_is_deleted
                        ),
                        annotation_span_scan._peerdb_version
                    ) AS latest_state
                FROM spans AS annotation_span_scan
                PREWHERE annotation_span_scan.project_id IN %(project_ids)s
                WHERE annotation_span_scan.id IN ({annotation_span_candidates})
                GROUP BY annotation_span_scan.id
            ) AS annotation_span_latest
            WHERE annotation_span_latest.identity_count = 1
              AND tupleElement(annotation_span_latest.latest_state, 3) = 0
        """
        annotation_span_join = (
            f"LEFT JOIN ({annotation_span_projects}) AS annotation_subject_span "
            "ON annotation_subject_span.id = a.observation_span_id"
        )
        annotation_subject_trace_id = (
            "if(a.trace_id IS NOT NULL, toString(a.trace_id), "
            "annotation_subject_span.trace_id)"
        )
        annotation_subject_project_id = (
            f"ifNull({stamp}, if(a.trace_id IS NOT NULL, "
            f"{trace_project_fallback}, annotation_subject_span.project_id))"
        )
        annotation_subject_trace_candidates = f"""
            SELECT DISTINCT annotation_subject_candidate.trace_id AS trace_id
            FROM (
                SELECT toString(trace_id) AS trace_id
                FROM ({annotation_trace_candidates})
                UNION ALL
                SELECT trace_id
                FROM ({annotation_span_projects})
            ) AS annotation_subject_candidate
            WHERE annotation_subject_candidate.trace_id != ''
        """

        # Other source types (call_execution, dataset_row, …) are out of
        # scope for trace dashboards.
        where_parts = [
            (
                f"({trace_project_scope}"
                " OR "
                "(a.observation_span_id IS NOT NULL "
                "AND a.observation_span_id != '' "
                "AND annotation_subject_span.id = a.observation_span_id "
                f"AND ({stamp} IS NULL OR {stamp} = annotation_subject_span.project_id) "
                "AND annotation_subject_span.project_id IN %(project_ids)s)"
                ")"
            ),
            "a.is_deleted = 0",
            "a.deleted = 0",
            "a.created_at >= %(start_date)s",
            "a.created_at < %(end_date)s",
            "a.label_id = toUUID(%(annotation_label_id)s)",
        ]

        if self.organization_id:
            where_parts.append(
                "a.organization_id = toUUID(%(annotation_organization_id)s)"
            )

        trace_filters = [
            item
            for item in self.global_filters + per_metric_filters
            if item.get("source", "traces") in ("traces", "", "all", "both")
        ]
        presence_filters = [
            item for item in trace_filters if self._is_presence_filter(item)
        ]
        span_filters = [
            item
            for item in trace_filters
            if (item.get("metric_type") or item.get("type"))
            in ("system_metric", "custom_attribute")
            and not self._is_presence_filter(item)
        ]
        membership_filters = [
            item
            for item in trace_filters
            if (item.get("metric_type") or item.get("type"))
            in ("eval_metric", "annotation_metric")
        ]
        if len(presence_filters) + len(span_filters) + len(membership_filters) != len(
            trace_filters
        ):
            raise InvalidMetricCombinationError(
                "Unsupported annotation dashboard trace filter"
            )

        where_parts.extend(
            self._build_presence_filter_predicates(
                presence_filters,
                outer_project_expr=annotation_subject_project_id,
                outer_trace_expr=annotation_subject_trace_id,
                params=params,
            )
        )

        joins = [trace_project_join, annotation_span_join]
        if span_filters:
            id_resolved_filters = [
                item
                for item in span_filters
                if (item.get("metric_type") or item.get("type")) == "system_metric"
                and (
                    item.get("metric_name") or item.get("name") or item.get("id", "")
                ).lower()
                in _ID_RESOLVED_NAMES
            ]
            if self._direct_end_users_available and id_resolved_filters:
                raise InvalidMetricCombinationError(
                    "Resolved user/session filters are not supported for annotation "
                    "dashboard metrics"
                )

            span_predicates = [
                "(s.parent_span_id IS NULL OR s.parent_span_id = '')",
                "s._peerdb_is_deleted = 0",
            ]

            for filter_index, item in enumerate(span_filters):
                filter_type = item.get("metric_type") or item.get("type", "")
                canonical_filter = item.get("canonical_filter")
                if filter_type == "custom_attribute" and isinstance(
                    canonical_filter, dict
                ):
                    predicate, predicate_params = compile_span_attribute_row_predicate(
                        canonical_filter,
                        index=filter_index,
                        project_ids=self.project_ids,
                    )
                    span_predicates.append(
                        self._qualify_span_expression(predicate, alias="s")
                    )
                    params.update(predicate_params)
                    continue

                filter_name = (
                    item.get("metric_name") or item.get("name") or item.get("id", "")
                )
                if filter_type == "system_metric" and filter_name.lower() == "tags":
                    span_predicates.append(
                        self._build_tags_filter_predicate(
                            item,
                            param_prefix=f"_ann_span_filter_{filter_index}_tags",
                            index=filter_index,
                            params=params,
                            alias="s",
                        )
                    )
                    continue
                operation = item.get("operator", "")
                if filter_type == "system_metric":
                    metric_key = filter_name.lower()
                    if metric_key not in SYSTEM_METRICS:
                        raise InvalidMetricCombinationError(
                            f"Unsupported annotation dashboard filter: {filter_name}"
                        )
                    string_expression = self._string_filter_column_expression(
                        metric_key
                    )
                    expression = self._qualify_span_expression(
                        string_expression or self._system_metric_expression(metric_key),
                        alias="s",
                    )
                    is_string_filter = string_expression is not None
                else:
                    key_param = f"_ann_span_filter_{filter_index}_key"
                    params[key_param] = _validate_attribute_key(filter_name)
                    attribute_type = item.get("attribute_type", "string")
                    attribute_map = {
                        "number": "span_attr_num",
                        "boolean": "span_attr_bool",
                    }.get(attribute_type, "span_attr_str")
                    expression = f"s.{attribute_map}[%({key_param})s]"
                    is_string_filter = attribute_type not in ("number", "boolean")

                if filter_type == "system_metric" and operation in (
                    "is_set",
                    "is_not_set",
                ):
                    span_predicates.append(
                        self._system_metric_presence_predicate(
                            metric_key,
                            expression,
                            operation,
                            is_string=is_string_filter,
                        )
                    )
                    continue

                if (
                    filter_type == "system_metric"
                    and filter_name.lower() in _NULL_ABSENT_METRICS
                    and operation in ("is_set", "is_not_set")
                ):
                    null_test = "IS NOT NULL" if operation == "is_set" else "IS NULL"
                    span_predicates.append(f"{expression} {null_test}")
                    continue

                if operation in (
                    "is_set",
                    "is_not_set",
                    "is_numeric",
                    "is_not_numeric",
                ):
                    span_predicates.append(
                        f"{expression} {FILTER_OPERATORS[operation]}"
                    )
                    continue

                value = item.get("value")
                if operation in ("between", "not_between"):
                    if not isinstance(value, list) or len(value) != 2:
                        raise InvalidMetricCombinationError(
                            "Annotation dashboard range filters require two values"
                        )
                    low_key = f"_ann_span_filter_{filter_index}_low"
                    high_key = f"_ann_span_filter_{filter_index}_high"
                    negation = "NOT " if operation == "not_between" else ""
                    span_predicates.append(
                        f"{expression} {negation}BETWEEN %({low_key})s "
                        f"AND %({high_key})s"
                    )
                    coerce = (
                        _coerce_string_filter_value
                        if is_string_filter
                        else _coerce_filter_value
                    )
                    params[low_key] = coerce(value[0], "equal_to")
                    params[high_key] = coerce(value[1], "equal_to")
                    continue

                operator = _get_operator_symbol(operation)
                if not operator:
                    raise InvalidMetricCombinationError(
                        f"Unsupported annotation dashboard filter operation: {operation}"
                    )
                value_key = f"_ann_span_filter_{filter_index}_value"
                span_predicates.append(f"{expression} {operator} %({value_key})s")
                params[value_key] = (
                    _coerce_string_filter_value(value, operation)
                    if is_string_filter
                    else _coerce_filter_value(value, operation)
                )

            filtered_spans_source = self._annotation_filter_spans_source(
                span_filters,
                params,
            )
            # PREWHERE is valid only for physical table reads. V2 may return a
            # latest-state replay, time-fenced FINAL, or ID-remapped subquery;
            # filter those winners in WHERE, preserving their inner scan bounds.
            derived_source = filtered_spans_source.lstrip().startswith("(")
            scope_keyword = "WHERE" if derived_source else "PREWHERE"
            predicate_keyword = "AND" if derived_source else "WHERE"
            filtered_trace_ids = f"""
                SELECT DISTINCT s.project_id, s.trace_id
                FROM {filtered_spans_source}
                {scope_keyword} s.project_id IN %(project_ids)s
                  AND s.trace_id IN ({annotation_subject_trace_candidates})
                {predicate_keyword} {" AND ".join(span_predicates)}
            """
            where_parts.append(
                f"({annotation_subject_project_id}, "
                f"{annotation_subject_trace_id}) IN ({filtered_trace_ids})"
            )

        if membership_filters:
            membership_clauses, membership_params = self._build_subquery_filters(
                membership_filters,
                params,
                "ann_metric_",
                project_id_expr=annotation_subject_project_id,
                trace_id_expr=annotation_subject_trace_id,
            )
            if len(membership_clauses) != len(membership_filters):
                raise InvalidMetricCombinationError(
                    "Unsupported annotation dashboard metric filter"
                )
            where_parts.extend(membership_clauses)
            params.update(membership_params)

        query = (
            f"SELECT {', '.join(select_parts)}\n"
            f"FROM model_hub_score AS a FINAL\n"
            f"{' '.join(join for join in joins if join)}\n"
            f"WHERE {' AND '.join(where_parts)}\n"
            f"{self._group_by(group_parts)}\n"
            f"ORDER BY {', '.join(order_parts)}"
        )
        return query, params

    # ------------------------------------------------------------------
    # Custom attribute metric
    # ------------------------------------------------------------------

    def _build_custom_attr_query(
        self,
        metric: dict,
        aggregation: str,
        bucket_fn: str,
        per_metric_filters: list[dict],
        params: dict,
    ) -> tuple[str, dict]:
        attr_key = _validate_attribute_key(metric.get("attribute_key", ""))
        attr_type = metric.get("attribute_type", "number")
        attr_key_param = "custom_metric_attr_key"
        params[attr_key_param] = attr_key

        if attr_type == "number":
            attr_map = "span_attr_num"
            col_expr = f"{attr_map}[%({attr_key_param})s]"
        elif attr_type in ("string", "text"):
            if aggregation in DASHBOARD_NUMERIC_ONLY_AGGREGATIONS:
                raise InvalidMetricCombinationError(
                    f"'{aggregation}' can't be applied to the text attribute "
                    f"'{attr_key}'. Use count or count distinct, or pick a "
                    f"numeric attribute."
                )
            attr_map = "span_attr_str"
            col_expr = f"{attr_map}[%({attr_key_param})s]"
        elif attr_type == "boolean":
            if aggregation in DASHBOARD_NUMERIC_ONLY_AGGREGATIONS:
                raise InvalidMetricCombinationError(
                    f"'{aggregation}' can't be applied to the boolean attribute "
                    f"'{attr_key}'. Use count or count distinct."
                )
            attr_map = "span_attr_bool"
            col_expr = f"{attr_map}[%({attr_key_param})s]"
        else:
            raise InvalidMetricCombinationError(
                "Structured array/map attributes can be filtered, but cannot be "
                "used as dashboard metric values."
            )

        agg_expr = AGGREGATIONS.get(aggregation, "avg({col})").format(col=col_expr)

        select_parts = [self._time_bucket_select(bucket_fn, "start_time")]
        group_parts = ["time_bucket"]
        order_parts = ["time_bucket"]

        breakdown_infos = self._resolve_all_breakdowns(params)
        if any(breakdown["type"] == "annotation" for breakdown in breakdown_infos):
            raise InvalidMetricCombinationError(
                "Annotation breakdowns are not supported for custom-attribute "
                "dashboard metrics."
            )
        breakdown_expr = None
        if len(breakdown_infos) == 1:
            breakdown_expr = breakdown_infos[0]["expr"]
        elif breakdown_infos:
            parts = ", ' / ', ".join(
                f"toString({breakdown['expr']})" for breakdown in breakdown_infos
            )
            breakdown_expr = f"concat({parts})"
        if breakdown_expr:
            select_parts.append(f"{breakdown_expr} AS breakdown_value")
            group_parts.append("breakdown_value")
            order_parts.append("breakdown_value")

        select_parts.append(f"{agg_expr} AS value")

        where_clauses, params = self._build_where_clauses(
            "spans", "start_time", per_metric_filters, params
        )
        # Missing Map keys are not metric observations. Besides preventing a
        # default empty string/zero from entering count/avg results, this lets
        # ClickHouse use the deployed typed-Map key bloom index instead of
        # deserializing the value Map for every span in the window.
        where_clauses.append(f"mapContains({attr_map}, %({attr_key_param})s)")
        where_clauses.extend(
            breakdown["presence_predicate"]
            for breakdown in breakdown_infos
            if breakdown.get("presence_predicate")
        )

        subquery_clauses = self._build_subquery_filters(
            self.global_filters + per_metric_filters, params, "ca_"
        )
        params.update(subquery_clauses[1])

        all_where = where_clauses
        if subquery_clauses[0]:
            all_where += subquery_clauses[0]
        all_where.extend(
            self._build_presence_filter_predicates(
                self.global_filters + per_metric_filters,
                outer_project_expr="spans.project_id",
                outer_trace_expr="spans.trace_id",
                params=params,
            )
        )

        spans_flat = self._spans_source(
            None,
            per_metric_filters,
            "spans",
            params=params,
        )

        if self.group_by:
            if len(breakdown_infos) != 1 or not breakdown_expr:
                raise InvalidMetricCombinationError(
                    "Group by requires one scalar attribute or tag."
                )
            dimension = (
                "arrayJoin(arrayDistinct(JSONExtract(tags, 'Array(String)')))"
                if self.group_by["type"] == "tag"
                else str(breakdown_expr)
            )
            return self._build_group_by_query(
                source=spans_flat,
                bucket_fn=bucket_fn,
                dimension=dimension,
                metric_value=col_expr,
                aggregate=AGGREGATIONS.get(aggregation, "avg({col})").format(
                    col="group_metric_value"
                ),
                predicates=all_where,
                params=params,
            )

        query = (
            f"SELECT {', '.join(select_parts)}\n"
            f"FROM {spans_flat}\n"
            f"WHERE {' AND '.join(all_where)}\n"
            f"{self._group_by(group_parts)}\n"
            f"ORDER BY {', '.join(order_parts)}"
        )
        return query, params

    # ------------------------------------------------------------------
    # Build all queries
    # ------------------------------------------------------------------

    def build_all_queries(self) -> list[tuple[str, dict, dict]]:
        """Build queries for all metrics.

        Returns:
            List of (sql, params, metric_info) tuples.
        """
        results = []
        for metric in self.metrics:
            sql, params = self.build_metric_query(metric)
            results.append((sql, params, self.metric_info(metric)))
        return results

    def metric_info(self, metric: dict) -> dict:
        """Build the response metadata for a single metric.

        Exposed so callers can construct the metric's ``metric_info`` without
        building its SQL — e.g. to attach a per-metric error when the build or
        execution fails, keeping the rest of the dashboard's widgets intact.
        """
        return {
            "id": metric.get("id", ""),
            "name": metric.get("display_name")
            or metric.get("displayName")
            or metric.get("name", ""),
            "type": metric.get("type", "system_metric"),
            "aggregation": self._legacy_annotation_aggregations.get(
                (
                    metric.get("label_id") or metric.get("name", ""),
                    metric.get("aggregation", "avg"),
                ),
                metric.get("aggregation", "avg"),
            ),
        }

    # ------------------------------------------------------------------
    # Result formatting
    # ------------------------------------------------------------------

    def _metric_type_for_info(self, metric_info: Mapping[str, Any]) -> str:
        metric_type = metric_info.get("type")
        if isinstance(metric_type, str) and metric_type:
            return metric_type
        metric_id = metric_info.get("id")
        metric_name = metric_info.get("name")
        for metric in self.metrics:
            if (metric_id and metric.get("id") == metric_id) or (
                metric_name and metric.get("name") == metric_name
            ):
                return str(metric.get("type", "system_metric"))
        if len(self.metrics) == 1:
            return str(self.metrics[0].get("type", "system_metric"))
        return "system_metric"

    def _breakdown_slots_for_metric(
        self, metric_info: Mapping[str, Any]
    ) -> list[tuple[str, str]]:
        """Describe the breakdown slots emitted in ``breakdown_value``."""
        if not self.breakdowns:
            return []
        metric_type = self._metric_type_for_info(metric_info)
        if metric_type == "annotation_metric":
            return [("other", "annotation")]

        from tracer.services.clickhouse.filter_value_reads import (
            system_metric_url_source_spec,
        )

        slots: list[tuple[str, str]] = []
        if metric_type == "eval_metric":
            for bd in self.breakdowns:
                raw_name = bd.get("name") or bd.get("id") or ""
                bd_name = str(raw_name).lower()
                bd_type = bd.get("type", "system_metric")
                if bd_type == "custom_attribute":
                    slots.append(
                        ("custom_attribute", _validate_attribute_key(str(raw_name)))
                    )
                elif (
                    bd_name in EVAL_SOURCE_DIMENSIONS
                    or bd_name == EVAL_DATASET_DIMENSION
                    or bd_name == "project"
                    or bd_type == "eval_metric"
                ):
                    slots.append(("other", bd_name))
                elif bd_name == "tag":
                    slots.append(("eval_tag", "tag"))
                elif bd_name in {"user", "user_id", "user_id_type"}:
                    slots.append(("end_user", bd_name))
                elif system_metric_url_source_spec(bd_name) is not None:
                    slots.append(("system_metric", bd_name))
                else:
                    slots.append(("other", bd_name))
            return slots

        for bd in self.breakdowns:
            if bd.get("source", "traces") in ("datasets", "simulation"):
                continue
            bd_type = bd.get("type", "system_metric")
            bd_name = str(bd.get("name", ""))
            if bd_type == "custom_attribute":
                attr_type = bd.get("attribute_type", "string")
                if attr_type in ("string", "text"):
                    slots.append(("custom_attribute", _validate_attribute_key(bd_name)))
                else:
                    slots.append(("other", bd_name))
            elif bd_type == "system_metric":
                if bd_name in {"skill", "skill_version", "skill_agent", "project"}:
                    slots.append(("other", bd_name))
                elif bd_name in {"user", "user_id", "user_id_type"}:
                    slots.append(("end_user", bd_name))
                elif system_metric_url_source_spec(bd_name) is not None:
                    slots.append(("system_metric", bd_name))
                else:
                    slots.append(("other", bd_name))
            else:
                slots.append(("other", bd_name))
        return slots

    def _breakdown_label_parts(
        self, label: str, slots: list[tuple[str, str]]
    ) -> tuple[str, list[str]]:
        """The fixed prefix of a breakdown label, and its part per slot. A label
        that does not split into the slots is one part."""
        if self.group_by:
            # One dimension: ``value:<text>``, or the rest under ``other``.
            prefix = "value:" if label.startswith("value:") else ""
            return prefix, [label[len(prefix) :]]
        parts = label.split(" / ") if len(slots) > 1 else [label]
        return "", parts if len(parts) == len(slots) else [label]

    def _links_may_need_a_verdict(
        self,
        labels_by_metric: list[tuple[dict, list[str]]],
        organization: Any,
        memo: dict[Any, Any],
    ) -> bool:
        """Whether a recording verdict can matter for the widget's link labels
        (``link_values_may_need_a_verdict``)."""
        values: dict[str | None, set[str]] = {None: set()}
        for metric_info, labels in labels_by_metric:
            slots = self._breakdown_slots_for_metric(metric_info)
            for label in labels:
                _prefix, parts = self._breakdown_label_parts(label, slots)
                if len(parts) != len(slots):
                    continue
                for (slot_kind, slot_key), part in zip(slots, parts, strict=True):
                    if slot_kind == "custom_attribute":
                        values.setdefault(slot_key, set()).add(part)
        return any(
            link_values_may_need_a_verdict(
                organization, parts, attribute_key=key, memo=memo
            )
            for key, parts in values.items()
        )

    def _publishable_labels(self, rows: list[dict]) -> Collection[str]:
        """The labels among which the published series are (``rank_and_cap_series``),
        and as many again: rows of an unset user are left out later."""
        totals: dict[str, float] = {}
        for row in rows:
            label = row.get("breakdown_value")
            if isinstance(label, str):
                totals[label] = totals.get(label, 0) + (row.get("value") or 0)
        if self.group_by:
            # SQL has already bounded these.
            return totals.keys()
        return set(
            sorted(totals, key=totals.__getitem__, reverse=True)[
                : 2
                * settings.DASHBOARD_BREAKDOWN_MAX_SERIES  # type: ignore[misc]  # a runtime setting
            ]
        )

    @staticmethod
    def _skill_agent_label(label: str) -> _BreakdownLabel | None:
        try:
            parts = json.loads(label)
        except ValueError:
            return None
        if not isinstance(parts, list) or not all(isinstance(p, str) for p in parts):
            return None
        return _BreakdownLabel(
            tuple((part, not value_holds_a_url(part)) for part in parts), as_json=True
        )

    def gate_breakdown_results(
        self,
        metric_results: list[tuple[dict, list[dict]]],
        *,
        organization: Any = None,
        deadline: "ReadDeadline | None" = None,
        trace_execute: "EvidenceExecute | None" = None,
        memo: dict[Any, Any] | None = None,
        degrade_on_lookup_error: bool = False,
        analytics: "QueryExecutor | None" = None,
    ) -> list[tuple[dict, list[dict]]]:
        """Gate URL-bearing dashboard breakdown labels by trace recording verdicts.

        Every row keeps its numbers. A label is shown as it is when no recording
        verdict can matter (``link_values_may_need_a_verdict``, no lookup at
        all) or when each of its parts that holds a URL has a source trace that
        keeps its recordings. Any other such part (withheld, or without a
        verdict: a slot with no span source such as an annotation label, an end
        user without ``analytics`` to look it up, a label that does not split
        into the breakdown slots, a failed or timed-out lookup, a read-only
        lane, a series too small to be published) reads ``[link not shown N]``,
        with one number per distinct part in all metrics of the widget.

        ``breakdown_lookup_over_budget`` marks a metric whose lookup was stopped
        at a read or time limit. With ``degrade_on_lookup_error`` (the
        exact-snapshot worker), a metric whose lookup failed is marked degraded,
        so the snapshot is not published and the refresh is retried. A lookup
        stopped at a limit is not a failure: the retry would stop there again.
        """
        if not self.breakdowns or not metric_results:
            return metric_results
        # The distinct labels that hold a link, of each metric.
        holds_link: dict[str, bool] = {}
        labels_by_metric: list[tuple[dict, list[str]]] = []
        for metric_info, rows in metric_results:
            labels = dict.fromkeys(
                row["breakdown_value"]
                for row in rows
                if isinstance(row.get("breakdown_value"), str)
            )
            for label in labels:
                if label not in holds_link:
                    holds_link[label] = value_holds_a_url(label)
            labels_by_metric.append(
                (metric_info, [label for label in labels if holds_link[label]])
            )
        if not any(labels for _metric_info, labels in labels_by_metric):
            return metric_results

        from tracer.services.clickhouse.filter_value_reads import (
            system_metric_url_source_spec,
        )
        from tracer.services.simulation_recordings import RecordingLookupUnavailable

        active_memo: dict[Any, Any] = memo if memo is not None else {}
        lookup_failed = False
        try:
            if not self._links_may_need_a_verdict(
                labels_by_metric, organization, active_memo
            ):
                return metric_results
        except RecordingLookupUnavailable:
            lookup_failed = True

        start_date, end_date = self.parse_time_range()
        project_ids = [str(project) for project in self.project_ids if project]
        if deadline is not None:
            # The widget is still finished after the lookups, on what they
            # leave of the same wall.
            wall_ms = int((deadline.total_ms - deadline.elapsed_ms()) * 0.8)
            if not degrade_on_lookup_error:
                wall_ms = min(wall_ms, _BREAKDOWN_LOOKUP_REQUEST_WALL_MS)
            deadline = ReadDeadline.start(max(1, wall_ms))
        # The verdicts of each slot, shared by the metrics of the widget: they
        # are split by the same values.
        decided: dict[tuple[str, str, bool], UrlValueVerdicts] = {}
        gated_infos: list[dict] = []
        masked_by_metric: list[dict[str, _BreakdownLabel]] = []

        # What each metric looks up, collected first: the lookups of a widget
        # share its time.
        needed_by_metric: list[dict[tuple[int, str, str], list[str]]] = []
        for (metric_info, link_labels), (_info, rows) in zip(
            labels_by_metric, metric_results, strict=True
        ):
            needed: dict[tuple[int, str, str], list[str]] = {}
            needed_by_metric.append(needed)
            if not link_labels:
                continue
            slots = self._breakdown_slots_for_metric(metric_info)
            publishable = self._publishable_labels(rows)

            for label in link_labels:
                _prefix, parts = self._breakdown_label_parts(label, slots)
                if label not in publishable or len(parts) != len(slots):
                    continue
                for slot_idx, part in enumerate(parts):
                    slot_kind, slot_key = slots[slot_idx]
                    if (
                        slot_kind in {"custom_attribute", "system_metric", "eval_tag"}
                        or (slot_kind == "end_user" and analytics is not None)
                    ) and value_holds_a_url(part):
                        needed.setdefault((slot_idx, slot_kind, slot_key), []).append(
                            part
                        )

        def widens(metric_info: dict) -> bool:
            return self._metric_type_for_info(metric_info) == "eval_metric"

        # The lookups still to run. A slot without a span source runs none.
        waiting = {
            (slot_kind, slot_key, widens(metric_info))
            for (metric_info, _labels), needed in zip(
                labels_by_metric, needed_by_metric, strict=True
            )
            for _slot_idx, slot_kind, slot_key in needed
            if slot_kind != "system_metric"
            or system_metric_url_source_spec(slot_key) is not None
        }
        for (metric_info, link_labels), needed in zip(
            labels_by_metric, needed_by_metric, strict=True
        ):
            masked: dict[str, _BreakdownLabel] = {}
            masked_by_metric.append(masked)
            if not link_labels:
                gated_infos.append(metric_info)
                continue

            slots = self._breakdown_slots_for_metric(metric_info)
            widen_on_miss = widens(metric_info)
            verdicts_by_slot: dict[int, UrlValueVerdicts] = {}
            for (slot_idx, slot_kind, slot_key), candidates in needed.items():
                slot = (slot_kind, slot_key, widen_on_miss)
                known = decided.get(slot, _NO_URL_VERDICTS)
                candidates = [
                    value
                    for value in candidates
                    if value not in known.served
                    and value not in known.withheld
                    and value not in known.omitted
                ]
                attribute_key: str | None = None
                use_tag_array = False
                if slot_kind == "custom_attribute":
                    value_sql = "attrs_string[%(sv_key)s]"
                    held_sql = "mapContains(attrs_string, %(sv_key)s)"
                    attribute_key = slot_key
                elif slot_kind == "eval_tag":
                    value_sql = "toString(tags)"
                    held_sql = "tags != '' AND tags != '[]'"
                elif slot_kind == "end_user":
                    value_sql = held_sql = ""
                else:
                    spec = system_metric_url_source_spec(slot_key)
                    if spec is None:
                        continue
                    value_sql, held_sql, use_tag_array = spec

                # An equal share of the time left for each lookup still to run: a
                # long one leaves time for the others, a short one its rest.
                lookup_deadline = deadline
                if deadline is not None and len(waiting) > 1:
                    left_ms = deadline.total_ms - deadline.elapsed_ms()
                    lookup_deadline = ReadDeadline.start(
                        max(1, int(left_ms / len(waiting)))
                    )
                waiting.discard(slot)
                scope: dict[str, Any] = {
                    "project_ids": project_ids,
                    "window_start": start_date,
                    "window_end": end_date,
                    "widen_on_miss": widen_on_miss,
                    "slice_over_budget": True,
                    "organization": organization,
                    "deadline": lookup_deadline,
                    "trace_execute": trace_execute,
                    "memo": active_memo,
                }
                if not candidates:
                    verdicts = _NO_URL_VERDICTS
                elif slot_kind == "end_user" and analytics is not None:
                    from tracer.services.clickhouse.filter_value_reads import (
                        decide_end_user_url_values,
                    )

                    verdicts = decide_end_user_url_values(
                        analytics,
                        candidates,
                        source_column=(
                            "user_id_type" if slot_key == "user_id_type" else "user_id"
                        ),
                        **scope,
                    )
                else:
                    verdicts = decide_url_values(
                        candidates,
                        value_sql=value_sql,
                        held_sql=held_sql,
                        attribute_key=attribute_key,
                        use_tag_array=use_tag_array,
                        **scope,
                    )
                verdicts = known.joined(verdicts)
                decided[slot] = verdicts
                verdicts_by_slot[slot_idx] = verdicts

            for label in link_labels:
                if slots == [("other", "skill_agent")]:
                    agent_label = self._skill_agent_label(label)
                    if agent_label is not None:
                        masked[label] = agent_label
                        continue
                prefix, parts = self._breakdown_label_parts(label, slots)
                if len(parts) != len(slots):
                    masked[label] = _BreakdownLabel(((label, False),))
                    continue
                shown = tuple(
                    (
                        part,
                        part in verdicts_by_slot.get(slot_idx, _NO_URL_VERDICTS).served
                        or not value_holds_a_url(part),
                    )
                    for slot_idx, part in enumerate(parts)
                )
                if not all(is_shown for _part, is_shown in shown):
                    masked[label] = _BreakdownLabel(shown, prefix=prefix)

            lookups = verdicts_by_slot.values()
            updated_info = dict(metric_info)
            if any(verdicts.over_budget for verdicts in lookups):
                updated_info["breakdown_lookup_over_budget"] = True
            if degrade_on_lookup_error and (
                lookup_failed or any(verdicts.errored for verdicts in lookups)
            ):
                updated_info["query_complete"] = False
                updated_info["query_status"] = "degraded"
                updated_info["query_error_code"] = "query_failed"
            gated_infos.append(updated_info)

        placeholders = link_placeholders(
            part
            for masked in masked_by_metric
            for masked_label in masked.values()
            for part in masked_label.hidden()
        )
        gated_results: list[tuple[dict, list[dict]]] = []
        for metric_info, masked, (_info, rows) in zip(
            gated_infos, masked_by_metric, metric_results, strict=True
        ):
            labels_shown = {
                label: masked_label.render(placeholders)
                for label, masked_label in masked.items()
            }
            gated_results.append(
                (
                    metric_info,
                    [
                        (
                            {
                                **row,
                                "breakdown_value": labels_shown[row["breakdown_value"]],
                            }
                            if row.get("breakdown_value") in labels_shown
                            else row
                        )
                        for row in rows
                    ],
                )
            )
        return gated_results

    def format_results(
        self,
        metric_results: list[tuple[dict, list[dict]]],
        project_name_map: dict[str, str] | None = None,
        *,
        organization: Any = None,
        deadline: "ReadDeadline | None" = None,
        trace_execute: "EvidenceExecute | None" = None,
        memo: dict[Any, Any] | None = None,
        gate_breakdowns: bool = True,
    ) -> dict:
        """Format raw ClickHouse results into the response format.

        Args:
            metric_results: List of (metric_info, rows) tuples where rows
                are dicts with ``time_bucket``, ``value``, and optionally
                ``breakdown_value`` keys.
            project_name_map: Optional mapping of project UUID strings to
                human-readable project names.

        Returns:
            Response dict with ``metrics``, ``time_range``, and ``granularity``.
        """
        if gate_breakdowns:
            metric_results = self.gate_breakdown_results(
                metric_results,
                organization=organization,
                deadline=deadline,
                trace_execute=trace_execute,
                memo=memo,
            )
        start_date, end_date = self.parse_time_range()
        all_buckets = _generate_time_buckets(start_date, end_date, self.granularity)
        formatted_metrics = []

        # Check if any breakdown is by project (needs UUID→name resolution)
        has_project_breakdown = any(
            bd.get("name") == "project" for bd in self.breakdowns
        )
        trace_breakdowns = [
            bd
            for bd in self.breakdowns
            if bd.get("source", "traces") not in ("datasets", "simulation")
        ]
        user_breakdown_indices = tuple(
            idx
            for idx, bd in enumerate(trace_breakdowns)
            if bd.get("type", "system_metric") == "system_metric"
            and (bd.get("name") or bd.get("id") or "").lower() == "user"
        )

        skill_dimension = next(
            (
                bd.get("name")
                for bd in self.breakdowns
                if bd.get("type", "system_metric") == "system_metric"
                and bd.get("name")
                in {"skill", "skill_version", "skill_agent", "skill_file"}
            ),
            None,
        )
        skill_labels = {}
        if skill_dimension == "skill_file":
            from tracer.services.clickhouse.query_builders.filters import (
                skill_file_cohort_labels,
            )

            skill_labels = skill_file_cohort_labels(
                self.project_ids,
                {
                    str(row.get("breakdown_value"))
                    for _, rows in metric_results
                    for row in rows
                },
            )
        elif skill_dimension in {"skill", "skill_version"}:
            from tracer.services.clickhouse.query_builders.filters import (
                resolve_skill_cohort_catalog,
            )

            skill_labels = resolve_skill_cohort_catalog(self.project_ids)[
                skill_dimension
            ]

        for metric_info, rows in metric_results:
            metric_name = metric_info.get("name", "")
            metric_id = metric_info.get("id", "")
            unit = METRIC_UNITS.get(metric_name) or METRIC_UNITS.get(metric_id, "")

            # Group rows by breakdown value if present
            # Use a dict of {iso_timestamp: value} for easy merging
            series_data: dict[str, dict[str, Any]] = {}
            # Whole-window values, only from rows the statement marked as such.
            has_period_aggregate = any(row.get("is_period_aggregate") for row in rows)
            period_values: dict[str, Any] = {}
            period_sources: dict[str, set[str]] = {}
            for row in rows:
                raw_breakdown = row.get("breakdown_value", "total")
                if user_breakdown_indices and _is_missing_user_breakdown(
                    raw_breakdown,
                    user_breakdown_indices,
                    len(trace_breakdowns),
                ):
                    continue
                breakdown_key = str(raw_breakdown)
                if skill_dimension == "skill_file":
                    if breakdown_key not in skill_labels:
                        continue
                    breakdown_key = skill_labels[breakdown_key]
                elif skill_dimension in {"skill", "skill_version"}:
                    breakdown_key = skill_labels.get(breakdown_key, "Unknown skill")
                elif skill_dimension == "skill_agent":
                    project, service, agent = json.loads(breakdown_key)
                    project_name = (project_name_map or {}).get(project, project)
                    breakdown_key = (
                        f"{agent or 'Unnamed agent'} / {service} / {project_name}"
                    )
                # Resolve project UUID to name if breaking down by project
                if has_project_breakdown and project_name_map:
                    if " / " in breakdown_key:
                        # Multi-breakdown: resolve each segment independently
                        parts = breakdown_key.split(" / ")
                        parts = [project_name_map.get(p, p) for p in parts]
                        breakdown_key = " / ".join(parts)
                    else:
                        breakdown_key = project_name_map.get(
                            breakdown_key, breakdown_key
                        )
                if row.get("is_period_aggregate"):
                    period_values[breakdown_key] = _finite_rounded(row.get("value"))
                    period_sources.setdefault(breakdown_key, set()).add(
                        str(raw_breakdown)
                    )
                    continue
                if breakdown_key not in series_data:
                    series_data[breakdown_key] = {}
                ts = row.get("time_bucket", "")
                if hasattr(ts, "isoformat"):
                    # CH may return date or naive datetime; convert to
                    # timezone-aware datetime so keys match _generate_time_buckets
                    if isinstance(ts, date) and not isinstance(ts, datetime):
                        ts = datetime(ts.year, ts.month, ts.day, tzinfo=UTC)
                    elif hasattr(ts, "tzinfo") and ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    ts = ts.isoformat()
                val = row.get("value")
                if isinstance(val, float):
                    val = round(val, 6)
                series_data[breakdown_key][ts] = val

            if not series_data:
                series_data["total"] = {}
            # Exact window values are not additive: a label shared by several
            # raw breakdown values keeps the bucket fallback instead.
            for name, sources in period_sources.items():
                if len(sources) > 1:
                    period_values.pop(name, None)

            if self.group_by:
                from tracer.services.dashboard_group_by import group_by_series_label

                # SQL already bounded and reaggregated Other. A second cap
                # would silently discard that bucket (or one of the top values).
                # SQL rows arrive by name, so rank here with Other last.
                period_values = {
                    group_by_series_label(name): value
                    for name, value in period_values.items()
                }
                series_data = rank_series(
                    {
                        group_by_series_label(name): data
                        for name, data in series_data.items()
                    },
                    period_values=period_values if has_period_aggregate else None,
                    last="other",
                )
                series_total = len(series_data)
            else:
                series_data, series_total = rank_and_cap_series(
                    series_data,
                    period_values=period_values if has_period_aggregate else None,
                )
            series_total += metric_info.get("breakdown_series_below_cap", 0)

            # Preserve the ranked order from ``series_data``.
            series = []
            for name, data_map in series_data.items():
                filled = []
                for bucket_ts in all_buckets:
                    filled.append(
                        {
                            "timestamp": bucket_ts,
                            "value": data_map[bucket_ts]
                            if bucket_ts in data_map
                            else None,
                        }
                    )
                formatted_series: dict[str, Any] = {"name": name, "data": filled}
                if has_period_aggregate and name in period_values:
                    formatted_series["aggregate_value"] = period_values[name]
                series.append(formatted_series)

            formatted_metric = {
                "id": metric_info.get("id", ""),
                "name": metric_name,
                "aggregation": metric_info.get("aggregation", "avg"),
                "unit": unit,
                "series": series,
                "series_total": series_total,
                "series_truncated": len(series) < series_total,
            }
            if skill_dimension:
                formatted_metric["totals_note"] = "cohorts overlap; not additive"
            for metadata_field in DASHBOARD_QUERY_METADATA_FIELDS:
                if metadata_field in metric_info:
                    formatted_metric[metadata_field] = metric_info[metadata_field]
            if metric_info.get("error"):
                formatted_metric["error"] = metric_info["error"]
            formatted_metrics.append(formatted_metric)

        return {
            "metrics": formatted_metrics,
            "time_range": {
                "start": start_date.isoformat(),
                "end": end_date.isoformat(),
            },
            "granularity": self.granularity,
        }

    def format_distribution_results(
        self, metric_results: list[tuple[dict, list[dict]]]
    ) -> dict:
        """Format score buckets; rows without a numeric score are counted apart."""
        start_date, end_date = self.parse_time_range()
        formatted_metrics = []
        for metric_info, rows in metric_results:
            counts = {int(row["bucket_index"]): int(row["value"]) for row in rows}
            bounds = next((row for row in rows if int(row["bucket_index"]) >= 0), None)
            data = []
            if bounds is not None:
                low, high = float(bounds["score_min"]), float(bounds["score_max"])
                # Unrounded: these are the exact values the SQL bucketed against.
                inner = [
                    _distribution_edge(low, high, i) if high != low else low
                    for i in range(1, DISTRIBUTION_BUCKET_COUNT)
                ]
                edges = [low, *inner, high]
                for index in range(DISTRIBUTION_BUCKET_COUNT):
                    data.append(
                        {
                            "bucket_start": edges[index],
                            "bucket_end": edges[index + 1],
                            "value": counts.get(index, 0),
                        }
                    )
            formatted_metric = {
                "id": metric_info.get("id", ""),
                "name": metric_info.get("name", ""),
                "aggregation": "count",
                "unit": "",
                "series": [{"name": "total", "data": data}],
                "series_total": 1,
                "series_truncated": False,
                "unscored_count": counts.get(-1, 0),
            }
            for metadata_field in DASHBOARD_QUERY_METADATA_FIELDS:
                if metadata_field in metric_info:
                    formatted_metric[metadata_field] = metric_info[metadata_field]
            if metric_info.get("error"):
                formatted_metric["error"] = metric_info["error"]
            formatted_metrics.append(formatted_metric)
        return {
            "metrics": formatted_metrics,
            "time_range": {
                "start": start_date.isoformat(),
                "end": end_date.isoformat(),
            },
            "granularity": self.granularity,
        }

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    # System metric breakdown column map
    _BREAKDOWN_COL_MAP = {
        "project": "toString(project_id)",
        "model": "model",
        "status": "status",
        "service_name": "service_name",
        "span_kind": "observation_type",
        "provider": "provider",
        "environment": ENVIRONMENT_READ_SQL,
        "release": RELEASE_READ_SQL,
        "session": "toString(trace_session_id)",
        "user": (
            "dictGetOrDefault('end_users_dict', 'user_id', "
            "assumeNotNull(end_user_id), "
            "toString(assumeNotNull(end_user_id)))"
        ),
        "user_id_type": "dictGetOrDefault('end_users_dict', 'user_id_type', end_user_id, '')",
        "prompt_name": "dictGetOrDefault('prompt_dict', 'prompt_name', ifNull(prompt_version_id, toUUID('00000000-0000-0000-0000-000000000000')), '')",
        "prompt_version": prompt_version_label_expr("prompt_version_id"),
        "prompt_label": "dictGetOrDefault('prompt_label_dict', 'name', ifNull(prompt_label_id, toUUID('00000000-0000-0000-0000-000000000000')), '')",
        "tag": "arrayJoin(JSONExtract(tags, 'Array(String)'))",
    }

    _STRING_FILTER_COL = {
        "project": "toString(project_id)",
        "trace_count": "trace_id",
        "span_count": "id",
        "session_count": (
            "toString(nullIf(trace_session_id, "
            "toUUID('00000000-0000-0000-0000-000000000000')))"
        ),
        "user_count": SYSTEM_METRICS["user_count"][1],
        "status": "status",
        "model": "model",
        "service_name": "service_name",
        "span_kind": "observation_type",
        "provider": "provider",
        "environment": ENVIRONMENT_READ_SQL,
        "release": RELEASE_READ_SQL,
        "session": "toString(trace_session_id)",
        "user": "dictGetOrDefault('end_users_dict', 'user_id', end_user_id, toString(end_user_id))",
        "user_id_type": "dictGetOrDefault('end_users_dict', 'user_id_type', end_user_id, '')",
        "prompt_name": "dictGetOrDefault('prompt_dict', 'prompt_name', ifNull(prompt_version_id, toUUID('00000000-0000-0000-0000-000000000000')), '')",
        "prompt_version": prompt_version_label_expr("prompt_version_id"),
        "prompt_label": "dictGetOrDefault('prompt_label_dict', 'name', ifNull(prompt_label_id, toUUID('00000000-0000-0000-0000-000000000000')), '')",
        "tag": "arrayJoin(JSONExtract(tags, 'Array(String)'))",
    }

    def _build_annotation_companion_relation(
        self,
        alias: str,
        label_param: str,
        output_type: str,
        spans_source: str,
        params: dict,
    ) -> dict:
        """Latest, scoped trace memberships, not Score facts joined to spans.

        The clock/population comes from the caller's spans source. Only children
        referenced by this label's Scores are resolved all-time. Score IDs bound
        an ALL version replay: a sparse tombstone wins before label/org/live checks.
        Neither Score-created time nor a curated-trace liveness gate belongs here.
        """
        org_param = label_param.replace("label", "org")
        params[org_param] = str(self.organization_id or "")
        subject = f"{alias}_subject"
        if output_type in ("categorical", "choice"):
            selected = f"arrayDistinct(JSONExtract({subject}.value, 'selected', 'Array(String)'))"
            # A live empty selection must match, then disappear; it must not
            # masquerade as an unannotated trace under either LEFT JOIN mode.
            key = (
                f"arrayJoin(if(empty({selected}), [CAST(NULL, 'Nullable(String)')], "
                f"arrayMap(item -> toNullable(item), {selected})))"
            )
        elif output_type in ("text", "thumbs_up_down"):
            field = "text" if output_type == "text" else "value"
            key = (
                f"ifNull(JSONExtract({subject}.value, '{field}', 'Nullable(String)'), "
                "'(not set)')"
            )
        else:
            number = annotation_numeric_value_expr(alias=subject, nullable=True)
            rounding = ", 1" if output_type in ("numeric", "star") else ""
            key = f"if({number} IS NULL, '(not set)', toString(round({number}{rounding})))"

        relation = f"""
            WITH {alias}_traces AS (
                SELECT s.trace_id AS trace_id, any(s.project_id) AS project_id
                FROM {spans_source}
                WHERE s.project_id IN %(project_ids)s AND s._peerdb_is_deleted = 0
                  AND s.start_time >= %(start_date)s AND s.start_time < %(end_date)s
                  AND s.trace_id != '' AND s.trace_id != '{NIL_UUID}'
                GROUP BY s.trace_id
                HAVING uniqExact(s.project_id) = 1
            ), {alias}_children AS (
                SELECT id, tupleElement(span_state, 1) AS project_id,
                       tupleElement(span_state, 2) AS trace_id, toUInt8(1) AS matched
                FROM (
                    SELECT {alias}_span_scan.id AS id,
                           uniqExact(tuple({alias}_span_scan.project_id,
                                           {alias}_span_scan.trace_id)) AS identity_count,
                           argMax(tuple({alias}_span_scan.project_id,
                                        {alias}_span_scan.trace_id,
                                        {alias}_span_scan._peerdb_is_deleted),
                                  {alias}_span_scan._peerdb_version) AS span_state
                    FROM spans AS {alias}_span_scan
                    PREWHERE {alias}_span_scan.project_id IN %(project_ids)s
                    WHERE {alias}_span_scan.id IN (
                        SELECT {alias}_span_candidate.observation_span_id
                        FROM model_hub_score AS {alias}_span_candidate
                        PREWHERE {alias}_span_candidate.organization_id = toUUIDOrNull(%({org_param})s)
                            AND {alias}_span_candidate.label_id = toUUID(%({label_param})s)
                        WHERE notEmpty({alias}_span_candidate.observation_span_id)
                    )
                    GROUP BY {alias}_span_scan.id
                ) AS {alias}_span_latest
                WHERE identity_count = 1 AND tupleElement(span_state, 3) = 0
            ), {alias}_ids AS (
                SELECT DISTINCT {alias}_candidate.id AS id
                FROM model_hub_score AS {alias}_candidate
                PREWHERE {alias}_candidate.organization_id = toUUIDOrNull(%({org_param})s)
                    AND {alias}_candidate.label_id = toUUID(%({label_param})s)
                WHERE toString({alias}_candidate.trace_id) IN (SELECT trace_id FROM {alias}_traces)
                    OR {alias}_candidate.observation_span_id IN (SELECT id FROM {alias}_children)
            ), {alias}_scores AS (
                SELECT tupleElement(score_state, 1) AS value,
                       tupleElement(score_state, 4) AS source_type,
                       tupleElement(score_state, 5) AS trace_id,
                       tupleElement(score_state, 6) AS observation_span_id,
                       {nullable_score_project_expr("tupleElement(score_state, 7)")} AS tracer_project_id
                FROM (
                    SELECT argMax(tuple({alias}_score.value, {alias}_score.label_id,
                                        {alias}_score.organization_id, {alias}_score.source_type,
                                        {alias}_score.trace_id, {alias}_score.observation_span_id,
                                        {alias}_score.tracer_project_id, {alias}_score.deleted,
                                        {alias}_score._peerdb_is_deleted),
                                  {alias}_score._peerdb_version) AS score_state
                    FROM model_hub_score AS {alias}_score
                    PREWHERE {alias}_score.id IN (SELECT id FROM {alias}_ids)
                    GROUP BY {alias}_score.id
                ) AS {alias}_latest
                WHERE tupleElement(score_state, 8) = 0 AND tupleElement(score_state, 9) = 0
                  AND tupleElement(score_state, 2) = toUUID(%({label_param})s)
                  AND tupleElement(score_state, 3) = toUUIDOrNull(%({org_param})s)
                  AND source_type IN ('trace', 'observation_span')
            )
            SELECT DISTINCT project_id, trace_id, {key} AS group_key, toUInt8(1) AS matched
            FROM (
                SELECT {alias}_trace.project_id AS project_id,
                       {alias}_trace.trace_id AS trace_id, {alias}_live.value AS value
                FROM {alias}_scores AS {alias}_live
                LEFT JOIN {alias}_children AS {alias}_child
                    ON {alias}_child.id = {alias}_live.observation_span_id
                INNER JOIN {alias}_traces AS {alias}_trace
                    ON {alias}_trace.trace_id = if({alias}_live.source_type = 'trace',
                        toString({alias}_live.trace_id), {alias}_child.trace_id)
                WHERE (
                    ({alias}_live.source_type = 'trace' AND ifNull({alias}_live.observation_span_id, '') = '')
                    OR ({alias}_live.source_type = 'observation_span' AND ifNull({alias}_child.matched, 0) = 1
                        AND {alias}_child.project_id = {alias}_trace.project_id
                        AND ({alias}_live.trace_id IS NULL OR toString({alias}_live.trace_id) = {alias}_child.trace_id))
                ) AND ({alias}_live.tracer_project_id IS NULL OR {alias}_live.tracer_project_id = {alias}_trace.project_id)
            ) AS {subject}
        """
        return {
            "type": "annotation",
            "expr": (
                f"if(ifNull({alias}.matched, 0) = 0, '(not set)', "
                f"assumeNotNull({alias}.group_key))"
            ),
            "join": (
                f"LEFT JOIN ({relation}) AS {alias} "
                f"ON {alias}.project_id = s.project_id AND {alias}.trace_id = s.trace_id"
            ),
            "row_predicate": (
                f"(ifNull({alias}.matched, 0) = 0 OR {alias}.group_key IS NOT NULL)"
            ),
        }

    def _resolve_all_breakdowns(self, params: dict, *, spans_source: str | None = None):
        """Resolve all breakdowns into a list of {type, expr, join_clause} dicts.

        For system/custom_attribute breakdowns: expr is a column expression on spans.
        For annotation breakdowns: expr is a value extraction + join_clause for LEFT JOIN.

        Returns:
            List of breakdown info dicts. Empty list if no breakdowns.
        """
        result = []
        ann_idx = 0
        custom_attr_idx = 0
        for bd in self.breakdowns:
            bd_type = bd.get("type", "system_metric")
            bd_name = bd.get("name", "")
            bd_source = bd.get("source", "traces")

            # source="all" can still be a trace-side dimension.
            if bd_source in ("datasets", "simulation"):
                continue

            if bd_type == "system_metric" and bd_name in {
                "skill",
                "skill_version",
                "skill_agent",
                "skill_file",
            }:
                result.append(
                    {"type": "skill_cohort", "expr": "cohort_key", "join": None}
                )
                continue
            if bd_type == "system_metric":
                system_bd_name = (bd_name or bd.get("id") or "").lower()
                breakdown_expr = self._breakdown_column_expression(system_bd_name)
                if breakdown_expr is None and system_bd_name in SYSTEM_METRICS:
                    breakdown_expr = self._system_metric_expression(system_bd_name)
                if breakdown_expr is not None:
                    bd_info: dict[str, str | None] = {
                        "type": "column",
                        "expr": breakdown_expr,
                        "join": None,
                    }
                    if system_bd_name == "user":
                        bd_info["presence_predicate"] = _NON_EMPTY_END_USER_PREDICATE
                    result.append(bd_info)
                else:
                    self._reject_unknown_cataloged_system_dimension(
                        bd,
                        bd_name,
                        role="breakdown",
                    )

            elif bd_type == "custom_attribute":
                safe_name = _validate_attribute_key(bd_name)
                attr_type = bd.get("attribute_type", "string")
                if attr_type == "number":
                    attr_map = "span_attr_num"
                elif attr_type == "boolean":
                    attr_map = "span_attr_bool"
                elif attr_type in ("string", "text"):
                    attr_map = "span_attr_str"
                else:
                    raise InvalidMetricCombinationError(
                        "Structured array/map attributes cannot be used as a "
                        "dashboard breakdown."
                    )
                param_key = f"_custom_bd_key_{custom_attr_idx}"
                custom_attr_idx += 1
                params[param_key] = safe_name
                expr = f"{attr_map}[%({param_key})s]"
                result.append(
                    {
                        "type": "column",
                        "expr": expr,
                        "join": None,
                        "presence_predicate": (
                            f"mapContains({attr_map}, %({param_key})s)"
                        ),
                    }
                )

            elif bd_type == "annotation_metric":
                label_id = bd.get("label_id") or bd_name
                output_type = (
                    bd.get("output_type") or bd.get("outputType") or ""
                ).lower()
                if not output_type and label_id:
                    try:
                        from model_hub.models.develop_annotations import (
                            AnnotationsLabels,
                        )

                        lbl = (
                            AnnotationsLabels.objects.filter(id=label_id)
                            .values_list("type", flat=True)
                            .first()
                        )
                        if lbl:
                            output_type = lbl.lower()
                    except Exception:
                        pass

                alias = f"ann{ann_idx}"
                param_key = f"_ann_bd_label_{ann_idx}"
                params[param_key] = label_id
                ann_idx += 1

                result.append(
                    self._build_annotation_companion_relation(
                        alias,
                        param_key,
                        output_type,
                        spans_source
                        or self._spans_source(None, [], "s", params=params),
                        params,
                    )
                )

            elif bd_type == "eval_metric":
                eval_template_id = bd.get("config_id") or bd.get("label_id") or bd_name
                eval_template_id = self._resolve_eval_template_identity(
                    bd, eval_template_id
                )
                output_type = (
                    bd.get("output_type") or bd.get("outputType") or ""
                ).upper()
                # Auto-detect output type from PG if missing
                if not output_type and eval_template_id:
                    from django.core.exceptions import ValidationError

                    try:
                        from model_hub.models.evals_metric import EvalTemplate

                        et = EvalTemplate.objects.filter(id=eval_template_id).first()
                        if et:
                            output_type = (
                                (et.config or {})
                                .get("output", "SCORE")
                                .upper()
                                .replace("/", "_")
                            )
                    except (ValueError, ValidationError):
                        # A malformed legacy id cannot name a template.
                        output_type = ""

                alias = f"ev{ann_idx}"
                param_key = f"_ev_bd_cfg_{ann_idx}"
                params[param_key] = eval_template_id
                ann_idx += 1

                # A span with no matching eval row reads "(not set)". With
                # join_use_nulls off, ClickHouse fills the eval side of an
                # unmatched LEFT JOIN row with column defaults (id 0, score 0,
                # empty text), not NULL, so the label checks the constant
                # ``eval_matched`` marker each eval row carries: 1 on a match,
                # 0 (or NULL with join_use_nulls on) otherwise.
                not_matched = f"ifNull({alias}.eval_matched, 0) = 0"
                # Use materialized columns for fast extraction
                if output_type == "PASS_FAIL":
                    label_expr = eval_pass_fail_label_expr(
                        f"{alias}.eval_score", f"{alias}.eval_output_str"
                    )
                    val_expr = f"if({not_matched}, '(not set)', {label_expr})"
                elif output_type in ("CHOICE", "CHOICES"):
                    label_expr = eval_choice_label_expr(f"{alias}.eval_output_str")
                    val_expr = f"if({not_matched}, '(not set)', {label_expr})"
                else:
                    # SCORE: show as percentage
                    val_expr = (
                        f"if({not_matched}, '(not set)', "
                        f"toString(round({alias}.eval_score * 100)))"
                    )

                # Scope the eval rows to the workspace (or organization when no
                # workspace is set) and skip deleted rows, like the other eval
                # joins. Restrict the physical read to the immutable tenant,
                # template, and lower time bound before collapsing row versions
                # with LIMIT 1 BY id so ClickHouse avoids an unbounded FINAL
                # merge across the tenant's full usage_apicalllog history.
                # For breakdowns the outer query filters spans to the window;
                # omit an upper created_at < end_date bound because an eval can
                # finish after the span window closes (e.g. yesterday preset,
                # past custom ranges, or later eval runs over older traces)
                # while never finishing before its span.
                params["organization_id"] = self.organization_id
                params["workspace_id"] = self.workspace_id
                if "start_date" not in params:
                    start_date, _ = self.parse_time_range()
                    params["start_date"] = start_date
                eval_scope = (
                    f"{alias}.workspace_id = toUUID(%(workspace_id)s)"
                    if self.workspace_id
                    else f"{alias}.organization_id = toUUID(%(organization_id)s)"
                )
                scan_alias = f"usage_{alias}_scan"
                latest_alias = f"usage_{alias}_latest"
                scan_scope = (
                    f"{scan_alias}.workspace_id = toUUID(%(workspace_id)s)"
                    if self.workspace_id
                    else f"{scan_alias}.organization_id = toUUID(%(organization_id)s)"
                )
                # Keep the CDC columns on ``usage_*`` aliases so the v2
                # builder preserves ``_peerdb_version`` and
                # ``_peerdb_is_deleted``. Live/status predicates deliberately
                # stay outside LIMIT 1 BY so a tombstone cannot resurrect an
                # older successful version.
                eval_rows = exact_datetime_bounds_in_sql(
                    (
                        "(SELECT "
                        f"toUInt8(1) AS eval_matched, {latest_alias}.* "
                        "FROM ("
                        f"SELECT {_usage_eval_latest_projection(scan_alias)} "
                        f"FROM usage_apicalllog AS {scan_alias} "
                        f"PREWHERE {scan_scope} "
                        f"AND {scan_alias}.source_id = %({param_key})s "
                        f"AND {scan_alias}.created_at >= %(start_date)s "
                        f"ORDER BY {scan_alias}._peerdb_version DESC "
                        f"LIMIT 1 BY {scan_alias}.id"
                        f") AS {latest_alias} "
                        f"WHERE {latest_alias}._peerdb_is_deleted = 0 "
                        f"AND {latest_alias}.deleted = 0 "
                        f"AND {latest_alias}.status = 'success' "
                        f"AND {latest_alias}.eval_project_id != toUUID('{NIL_UUID}'))"
                    ),
                    params,
                    ("start_date",),
                )
                join_clause = (
                    f"LEFT JOIN {eval_rows} AS {alias} "
                    f"ON {alias}.eval_project_id = s.project_id "
                    f"AND {alias}.eval_trace_id = s.trace_id "
                    f"AND {alias}.source_id = %({param_key})s "
                    f"AND {eval_scope} "
                    f"AND {alias}.status = 'success' "
                    f"AND {alias}.deleted = 0"
                )
                result.append(
                    {"type": "annotation", "expr": val_expr, "join": join_clause}
                )

        return result

    def _breakdown_select(self, params: dict | None = None) -> str | None:
        """Return the SQL expression for the first breakdown, or None.
        Kept for backward compat — delegates to _resolve_all_breakdowns for single breakdown.
        """
        if not self.breakdowns:
            return None
        # For single-breakdown compat, just check first
        breakdowns = self._resolve_all_breakdowns(params if params is not None else {})
        if not breakdowns:
            return None
        bd = breakdowns[0]
        if bd["type"] == "annotation":
            return "__ANNOTATION_BREAKDOWN__"
        return bd["expr"]

    def _build_where_clauses(
        self,
        table: str,
        time_col: str,
        per_metric_filters: list[dict],
        params: dict,
    ) -> tuple[list[str], dict]:
        """Build base WHERE clauses for spans-based queries."""
        clauses = [
            "project_id IN %(project_ids)s",
            "_peerdb_is_deleted = 0",
            f"{time_col} >= %(start_date)s",
            f"{time_col} < %(end_date)s",
        ]

        # spans is partitioned by toYYYYMM(created_at) but the window is
        # filtered on start_time, so bound created_at too — otherwise no
        # partitions prune and the scan covers all history. Lower bound only
        # (created_at >= start_time always holds), so no in-window row drops.
        if time_col != "created_at" and self._spans_partitioned_by_created_at:
            clauses.append("created_at >= %(start_date)s - INTERVAL 1 DAY")

        # Apply global + per-metric system_metric filters directly
        # For string-comparable system metrics, use toString() to avoid UUID parse errors
        all_filters = self.global_filters + per_metric_filters
        # Skip filters that belong to other sources (e.g. simulation filters in trace queries)
        all_filters = [
            f for f in all_filters if f.get("source", "traces") in ("traces", "")
        ]
        from tracer.services.clickhouse.query_builders.filters import is_skill_filter
        from tracer.services.clickhouse.v2.query_builders.filters import (
            ClickHouseFilterBuilderV2,
        )

        skill_filters = [
            item.get("canonical_filter", item)
            for item in all_filters
            if is_skill_filter(item.get("canonical_filter", item))
        ]
        if skill_filters:
            skill_builder = ClickHouseFilterBuilderV2(project_ids=self.project_ids)
            try:
                predicate, skill_params = skill_builder.translate(skill_filters)
            except ValueError as exc:
                raise InvalidMetricCombinationError(str(exc)) from exc
            clauses.append("/* skill membership */ " + predicate)
            params.update(skill_params)
        idx = 0
        for filter_index, f in enumerate(all_filters):
            if is_skill_filter(f.get("canonical_filter", f)):
                continue
            f_type = f.get("metric_type", "")
            if f_type == "system_metric":
                f_name = (f.get("metric_name", "") or "").lower()
                if f_name in PRESENCE_SYSTEM_METRIC_FILTERS:
                    # Relational pseudo-columns are compiled by the caller
                    # once its concrete outer project/trace aliases are known.
                    continue
                if f_name == "tags":
                    clauses.append(
                        self._build_tags_filter_predicate(
                            f,
                            param_prefix=f"f_{idx}_tags",
                            index=idx,
                            params=params,
                        )
                    )
                    idx += 1
                    continue
                op = f.get("operator", "")
                val = f.get("value")
                # Use string-safe column for non-numeric metrics
                string_filter_col = self._string_filter_column_expression(f_name)
                is_string_filter = string_filter_col is not None
                if string_filter_col is not None:
                    col = string_filter_col
                elif f_name in SYSTEM_METRICS:
                    col = self._system_metric_expression(f_name)
                else:
                    self._reject_unknown_cataloged_system_dimension(
                        f,
                        f_name,
                        role="filter",
                    )
                    # Unknown filter metric — skip to prevent SQL injection
                    logger.warning("Skipping unknown filter metric: %s", f_name)
                    continue

                if op in ("is_set", "is_not_set"):
                    clauses.append(
                        self._system_metric_presence_predicate(
                            f_name, col, op, is_string=is_string_filter
                        )
                    )
                    continue

                # No-value operators
                if op in ("is_numeric", "is_not_numeric"):
                    op_tpl = FILTER_OPERATORS.get(op)
                    if op_tpl:
                        clauses.append(f"{col} {op_tpl}")
                    continue

                # Skip filters with empty values
                if val is None or val == "" or val == []:
                    continue

                # Between operators need two params
                if op in ("between", "not_between"):
                    if isinstance(val, list) and len(val) == 2:
                        lo_key = f"f_{idx}_lo"
                        hi_key = f"f_{idx}_hi"
                        coerce = (
                            _coerce_string_filter_value
                            if is_string_filter
                            else _coerce_filter_value
                        )
                        params[lo_key] = coerce(val[0], "equal_to")
                        params[hi_key] = coerce(val[1], "equal_to")
                        neg = "NOT " if op == "not_between" else ""
                        clauses.append(
                            f"{col} {neg}BETWEEN %({lo_key})s AND %({hi_key})s"
                        )
                        idx += 1
                    continue

                op_tpl = FILTER_OPERATORS.get(op)
                if op_tpl:
                    param_key = f"f_{idx}_val"
                    clause = f"{col} {op_tpl.format(prefix='f_', idx=idx)}"
                    params[param_key] = (
                        _coerce_string_filter_value(val, op)
                        if is_string_filter
                        else _coerce_filter_value(val, op)
                    )
                    clauses.append(clause)
                    idx += 1
            elif f_type == "custom_attribute":
                canonical_filter = f.get("canonical_filter")
                if isinstance(canonical_filter, dict):
                    predicate, predicate_params = compile_span_attribute_row_predicate(
                        canonical_filter,
                        index=idx,
                        project_ids=self.project_ids,
                    )
                    clauses.append(predicate)
                    params.update(predicate_params)
                    idx += 1
                    continue

                # Value counters do not advance for no-value/skipped filters.
                key_param = f"_legacy_attr_key_{filter_index}"
                params[key_param] = _validate_attribute_key(f.get("metric_name", ""))
                op = f.get("operator", "")
                val = f.get("value")
                attr_type = f.get("attribute_type", "string")
                if attr_type == "number":
                    col = f"span_attr_num[%({key_param})s]"
                elif attr_type == "boolean":
                    col = f"span_attr_bool[%({key_param})s]"
                else:
                    col = f"span_attr_str[%({key_param})s]"

                if op in ("is_set", "is_not_set", "is_numeric", "is_not_numeric"):
                    op_tpl = FILTER_OPERATORS.get(op)
                    if op_tpl:
                        clauses.append(f"{col} {op_tpl}")
                    continue

                if val is None or val == "" or val == []:
                    continue

                if op in ("between", "not_between"):
                    if isinstance(val, list) and len(val) == 2:
                        lo_key = f"f_{idx}_lo"
                        hi_key = f"f_{idx}_hi"
                        coerce = (
                            _coerce_string_filter_value
                            if attr_type not in ("number", "boolean")
                            else _coerce_filter_value
                        )
                        params[lo_key] = coerce(val[0], "equal_to")
                        params[hi_key] = coerce(val[1], "equal_to")
                        neg = "NOT " if op == "not_between" else ""
                        clauses.append(
                            f"{col} {neg}BETWEEN %({lo_key})s AND %({hi_key})s"
                        )
                        idx += 1
                    continue

                op_tpl = FILTER_OPERATORS.get(op)
                if op_tpl:
                    param_key = f"f_{idx}_val"
                    clause = f"{col} {op_tpl.format(prefix='f_', idx=idx)}"
                    params[param_key] = (
                        _coerce_string_filter_value(val, op)
                        if attr_type not in ("number", "boolean")
                        else _coerce_filter_value(val, op)
                    )
                    clauses.append(clause)
                    idx += 1

        return clauses, params

    def _build_subquery_filters(
        self,
        filters: list[dict],
        params: dict,
        prefix: str,
        trace_id_expr: str = "trace_id",
        project_id_expr: str = "project_id",
    ) -> tuple[list[str], dict]:
        """Build IN-subquery clauses for eval/annotation metric filters on spans."""
        clauses: list[str] = []
        extra_params: dict[str, Any] = {}
        idx = 0

        for f in filters:
            f_type = f.get("metric_type", "")
            # System/custom leaves are compiled by their own adapters. Never
            # drop an unsupported operation on a leaf owned by this adapter.
            if f_type not in ("eval_metric", "annotation_metric"):
                continue
            op = f.get("operator", "")
            op = {"is_not_null": "is_set", "is_null": "is_not_set"}.get(op, op)
            val = f.get("value")
            op_symbol = _get_operator_symbol(op)
            is_presence = op in ("is_set", "is_not_set")
            is_range = op in ("between", "not_between")
            if not op_symbol and not is_presence and not is_range:
                raise InvalidMetricCombinationError(
                    f"Unsupported {f_type} filter operation: {op}"
                )
            leaf_column, leaf_operator = _filter_leaf_identity(f)

            val_key = f"{prefix}{idx}_val"
            # Missing includes subjects with no matching Score/eval at all.
            # Negate the complete set of subjects with a present value, not a
            # nullable-value predicate inside the set of existing rows.
            membership = "NOT IN" if op == "is_not_set" else "IN"
            range_condition = ""
            if is_range:
                if not isinstance(val, list) or len(val) != 2:
                    raise InvalidMetricCombinationError(
                        "Range filters require two numeric values"
                    )
                try:
                    endpoints = [float(item) for item in val]
                    if any(isinstance(item, bool) for item in val) or not all(
                        map(math.isfinite, endpoints)
                    ):
                        raise ValueError
                except (TypeError, ValueError, OverflowError) as exc:
                    raise InvalidMetricCombinationError(
                        "Range filters require two finite numeric values"
                    ) from exc
                extra_params[f"{val_key}_low"], extra_params[f"{val_key}_high"] = (
                    endpoints
                )
                negation = "NOT " if op == "not_between" else ""
                range_condition = (
                    f"{negation}BETWEEN %({val_key}_low)s AND %({val_key}_high)s"
                )

            if f_type == "eval_metric":
                eval_id_key = f"{prefix}eval_id_{idx}"
                eval_template_id = f.get("metric_name", "")

                eval_template_id = self._resolve_eval_template_identity(
                    f, eval_template_id
                )

                # The eval template's configured output is the only
                # authoritative statement of what ``eval_score`` /
                # ``eval_output_str`` hold. Defaulting to SCORE compiled a
                # Float64 comparison for every choice/pass-fail filter whose
                # payload omitted the optional hint.
                output_type = self._eval_filter_output_type(f, eval_template_id)
                scope_key = f"{prefix}scope_id_{idx}"
                scan_alias = f"usage_{prefix}eval_filter_scan_{idx}"
                latest_alias = f"usage_{prefix}eval_filter_latest_{idx}"
                if self.workspace_id:
                    _sub_scope = f"{scan_alias}.workspace_id = toUUID(%({scope_key})s)"
                    _sub_scope_val = self.workspace_id
                else:
                    _sub_scope = (
                        f"{scan_alias}.organization_id = toUUID(%({scope_key})s)"
                    )
                    _sub_scope_val = self.organization_id

                # ``usage_apicalllog FINAL`` used to merge the tenant's full
                # history before applying this filter. Restrict the physical
                # read to the immutable tenant/template/time dimensions, then
                # collapse row versions. Live/status predicates deliberately
                # stay outside LIMIT 1 BY so a tombstone cannot resurrect an
                # older successful version.
                if output_type == "PASS_FAIL":
                    # Use the same score-or-text predicate as the time-series
                    # and breakdown paths, but retain this branch's bounded
                    # tenant/template/time latest-row subquery. The columns
                    # are unqualified inside the single derived table so the
                    # shared expression remains byte-identical everywhere.
                    # Filter values exposed by the dashboard API are the
                    # canonical labels ``Passed`` / ``Failed``.  Keep the
                    # shared truth predicate, but compare its result as the
                    # same String domain so ClickHouse never receives a
                    # Float64-vs-String predicate.  Numeric 1/0 values from
                    # older saved widgets are normalized by the helper too.
                    eval_col = eval_pass_fail_label_expr(
                        "eval_score", "eval_output_str"
                    )
                    filter_value = _coerce_pass_fail_filter_value(val, op)
                elif output_type in ("CHOICE", "CHOICES"):
                    eval_col = f"{latest_alias}.eval_output_str"
                    filter_value = _coerce_string_filter_value(val, op)
                elif output_type == "SCORE":
                    eval_col = f"{latest_alias}.eval_score"
                    filter_value = (
                        None
                        if is_presence or is_range
                        else _coerce_numeric_filter_operand(
                            val, op, leaf_column, leaf_operator
                        )
                    )
                else:
                    raise InvalidMetricCombinationError(
                        f"Unsupported eval filter output type: {output_type}"
                    )

                needs_raw_output = is_presence or is_range
                if needs_raw_output:
                    if is_range and output_type != "SCORE":
                        raise InvalidMetricCombinationError(
                            "Range filters require numeric eval output"
                        )
                    # The physical eval_score is non-nullable: absent, null,
                    # and invalid output all materialize as zero. Inspect raw
                    # typed output only for presence/ranges, preserving a real
                    # zero without projecting raw config for other comparisons.
                    filter_condition = eval_output_presence_expr(
                        f"JSONExtractString({latest_alias}.config), 'output', 'output'",
                        output_type,
                    )
                    if is_range:
                        filter_condition += f" AND {eval_col} {range_condition}"
                else:
                    filter_condition = f"{eval_col} {op_symbol} %({val_key})s"

                subquery = f"""({project_id_expr}, {trace_id_expr}) {membership} (
                    SELECT {latest_alias}.eval_project_id, {latest_alias}.eval_trace_id
                    FROM (
                        SELECT {_usage_eval_latest_projection(scan_alias, include_config=needs_raw_output)}
                        FROM usage_apicalllog AS {scan_alias}
                        PREWHERE {_sub_scope}
                          AND {scan_alias}.source_id = %({eval_id_key})s
                          AND {scan_alias}.created_at >= %(start_date)s
                          AND {scan_alias}.created_at < %(end_date)s
                        ORDER BY {scan_alias}._peerdb_version DESC
                        LIMIT 1 BY {scan_alias}.id
                    ) AS {latest_alias}
                    WHERE {latest_alias}._peerdb_is_deleted = 0
                      AND {latest_alias}.deleted = 0
                      AND {latest_alias}.status = 'success'
                      AND {latest_alias}.eval_project_id != toUUID('{NIL_UUID}')
                      AND {latest_alias}.eval_trace_id != ''
                      AND {filter_condition}
                )"""
                clauses.append(subquery)
                extra_params[eval_id_key] = eval_template_id
                extra_params[scope_key] = _sub_scope_val
                if not is_presence and not is_range:
                    extra_params[val_key] = filter_value
                idx += 1

            elif f_type == "annotation_metric":
                label_id_key = f"{prefix}label_id_{idx}"
                label_id = f.get("metric_name", "")
                ann_org_key = f"{prefix}ann_org_id_{idx}"
                annotation_alias = f"annotation_{prefix}filter_{idx}"
                # An annotation label's configured type is the only
                # authoritative statement of what its Score payload holds.
                # Defaulting to numeric compiled a Float64 predicate for every
                # text/categorical/thumbs filter whose payload omitted the
                # optional hint.
                resolved_output_type = f.get("output_type")
                if not resolved_output_type and _leaf_carries_canonical_filter(f):
                    resolved_output_type = resolve_annotation_label_output_type(
                        label_id, self.organization_id
                    )
                    if not resolved_output_type:
                        raise InvalidMetricCombinationError(
                            f"'{leaf_column}' is not a known annotation label, "
                            "so it cannot be used as a dashboard filter."
                        )
                output_type = str(resolved_output_type or "numeric").lower()
                filter_value = None
                if output_type in ("numeric", "number", "score", "star", "rating"):
                    filter_expr = annotation_numeric_value_expr(
                        alias=annotation_alias, nullable=True
                    )
                    if not is_presence and not is_range:
                        filter_value = _coerce_numeric_filter_operand(
                            val, op, leaf_column, leaf_operator
                        )
                    filter_condition = f"{filter_expr} IS NOT NULL"
                    if not is_presence:
                        comparison = (
                            range_condition
                            if is_range
                            else f"{op_symbol} %({val_key})s"
                        )
                        filter_condition += f" AND {filter_expr} {comparison}"
                elif output_type in ("categorical", "choice", "choices"):
                    selected_expr = (
                        f"JSONExtract({annotation_alias}.value, 'selected', "
                        "'Array(String)')"
                    )
                    if is_presence:
                        filter_condition = f"notEmpty({selected_expr})"
                    elif op in (
                        "equal_to",
                        "not_equal_to",
                        "str_contains",
                        "str_not_contains",
                    ):
                        negation = (
                            "NOT " if op in ("not_equal_to", "str_not_contains") else ""
                        )
                        filter_condition = (
                            f"notEmpty({selected_expr}) AND "
                            f"{negation}has({selected_expr}, %({val_key})s)"
                        )
                        # Categorical membership uses has(Array(String),
                        # String); even the legacy str_contains spelling is
                        # exact array membership rather than SQL LIKE.
                        filter_value = str(val)
                    elif op in ("contains", "not_contains"):
                        negation = "NOT " if op == "not_contains" else ""
                        filter_condition = (
                            f"notEmpty({selected_expr}) AND "
                            f"{negation}hasAny({selected_expr}, %({val_key})s)"
                        )
                        filter_value = _coerce_string_filter_value(val, op)
                    else:
                        raise InvalidMetricCombinationError(
                            f"Unsupported categorical annotation filter operation: {op}"
                        )
                elif output_type in ("thumbs_up_down", "text", "string"):
                    if is_range:
                        raise InvalidMetricCombinationError(
                            "Range filters require numeric annotation output"
                        )
                    filter_expr = (
                        f"JSONExtract({annotation_alias}.value, 'text', "
                        "'Nullable(String)')"
                    )
                    filter_value = _coerce_string_filter_value(val, op)
                    if output_type == "thumbs_up_down":
                        # The vote the annotation metric counts, however stored.
                        filter_expr = thumbs_vote_sql_expr(f"{annotation_alias}.value")
                        thumb_tokens = {
                            "thumbs up": "up",
                            "thumbs down": "down",
                            "thumbs_up": "up",
                            "thumbs_down": "down",
                            "up": "up",
                            "down": "down",
                            "true": "up",
                            "false": "down",
                        }

                        if isinstance(filter_value, list):
                            normalized_values = []
                            for thumb_value in filter_value:
                                if isinstance(thumb_value, bool):
                                    thumb_value = "up" if thumb_value else "down"
                                elif isinstance(thumb_value, str):
                                    thumb_value = thumb_tokens.get(
                                        thumb_value.strip().lower(), thumb_value
                                    )
                                normalized_values.append(thumb_value)
                            filter_value = normalized_values
                        elif isinstance(filter_value, bool):
                            filter_value = "up" if filter_value else "down"
                        elif isinstance(filter_value, str):
                            filter_value = thumb_tokens.get(
                                filter_value.strip().lower(), filter_value
                            )
                    if output_type == "thumbs_up_down":
                        # A blank or unknown vote matches no filter, negative included.
                        filter_condition = f"{filter_expr} IN ('up', 'down')"
                        if not is_presence:
                            filter_condition += (
                                f" AND {filter_expr} {op_symbol} %({val_key})s"
                            )
                    else:
                        filter_condition = f"{filter_expr} IS NOT NULL AND " + (
                            f"notEmpty({filter_expr})"
                            if is_presence
                            else f"{filter_expr} {op_symbol} %({val_key})s"
                        )
                else:
                    raise InvalidMetricCombinationError(
                        f"'{leaf_column}' annotations of type "
                        f"'{output_type}' cannot be filtered on a dashboard."
                    )
                # Keep FINAL for score-table latest/tombstone semantics and
                # bound the candidate set before JSON extraction. Annotation
                # rows may attach directly to a trace or only to an observation
                # span; resolve both with the same project-ownership rules used
                # by annotation metrics and union (project_id, trace_id) pairs
                # without fanout.
                filtered_annotations = f"""
                    SELECT
                        {annotation_alias}.trace_id AS trace_id,
                        {annotation_alias}.observation_span_id AS observation_span_id,
                        {annotation_alias}.tracer_project_id AS tracer_project_id
                    FROM model_hub_score AS {annotation_alias} FINAL
                    PREWHERE {annotation_alias}.label_id =
                                 toUUID(%({label_id_key})s)
                      AND {annotation_alias}.organization_id =
                          toUUID(%({ann_org_key})s)
                      AND {annotation_alias}.created_at >= %(start_date)s
                      AND {annotation_alias}.created_at < %(end_date)s
                    WHERE {annotation_alias}._peerdb_is_deleted = 0
                      AND {annotation_alias}.deleted = 0
                      AND {filter_condition}
                """
                span_alias = f"annotation_{prefix}span_filter_scan_{idx}"
                latest_span_alias = f"annotation_{prefix}span_filter_latest_{idx}"
                candidate_alias = f"annotation_{prefix}candidates_{idx}"
                direct_trace_candidates = f"""
                    SELECT DISTINCT direct_candidate.trace_id AS trace_id
                    FROM {candidate_alias} AS direct_candidate
                    WHERE direct_candidate.trace_id IS NOT NULL
                """
                if self._direct_trace_project_scope_available:
                    direct_trace_projects = _visible_trace_keys(direct_trace_candidates)
                    direct_recorded_project = (
                        "ifNull(direct_annotation.tracer_project_id, "
                        f"toUUID('{NIL_UUID}'))"
                    )
                    direct_trace_branch = f"""
                        SELECT
                            project_scoped_trace.owner_project_id AS project_id,
                            toString(project_scoped_trace.trace_id) AS trace_id
                        FROM {candidate_alias} AS direct_annotation
                        INNER JOIN ({direct_trace_projects}) AS project_scoped_trace
                          ON project_scoped_trace.trace_id = direct_annotation.trace_id
                         AND project_scoped_trace.recorded_project_id =
                             {direct_recorded_project}
                        WHERE direct_annotation.trace_id IS NOT NULL
                    """
                else:
                    direct_stamp = nullable_score_project_expr(
                        "direct_annotation.tracer_project_id"
                    )
                    direct_trace_project = (
                        "dictGet('trace_dict', 'project_id', "
                        "direct_annotation.trace_id)"
                    )
                    direct_trace_branch = f"""
                        SELECT
                            ifNull(
                                {direct_stamp},
                                {direct_trace_project}
                            ) AS project_id,
                            toString(direct_annotation.trace_id) AS trace_id
                        FROM {candidate_alias} AS direct_annotation
                        WHERE direct_annotation.trace_id IS NOT NULL
                          AND dictHas('trace_dict', direct_annotation.trace_id)
                          AND ifNull(
                                  {direct_stamp},
                                  {direct_trace_project}
                              ) IN %(project_ids)s
                    """
                span_stamp = nullable_score_project_expr(
                    "span_annotation.tracer_project_id"
                )
                subquery = f"""({project_id_expr}, {trace_id_expr}) {membership} (
                    WITH {candidate_alias} AS ({filtered_annotations})
                    SELECT DISTINCT
                        annotation_membership.project_id,
                        annotation_membership.trace_id
                    FROM (
                        {direct_trace_branch}
                        UNION ALL
                        SELECT
                            tupleElement(
                                {latest_span_alias}.latest_state, 3
                            ) AS project_id,
                            tupleElement(
                                {latest_span_alias}.latest_state, 1
                            ) AS trace_id
                        FROM {candidate_alias} AS span_annotation
                        INNER JOIN (
                            SELECT
                                {span_alias}.id AS id,
                                uniqExact(
                                    tuple(
                                        {span_alias}.project_id,
                                        {span_alias}.trace_id
                                    )
                                ) AS identity_count,
                                argMax(
                                    tuple(
                                        {span_alias}.trace_id,
                                        {span_alias}._peerdb_is_deleted,
                                        {span_alias}.project_id
                                    ),
                                    {span_alias}._peerdb_version
                                ) AS latest_state
                            FROM spans AS {span_alias}
                            PREWHERE {span_alias}.project_id IN %(project_ids)s
                            WHERE {span_alias}.id IN (
                                SELECT observation_span_id
                                FROM {candidate_alias}
                                WHERE observation_span_id IS NOT NULL
                                  AND observation_span_id != ''
                            )
                            GROUP BY {span_alias}.id
                        ) AS {latest_span_alias}
                          ON {latest_span_alias}.id =
                             span_annotation.observation_span_id
                        WHERE span_annotation.observation_span_id IS NOT NULL
                          AND span_annotation.observation_span_id != ''
                          AND {latest_span_alias}.identity_count = 1
                          AND tupleElement(
                                  {latest_span_alias}.latest_state, 2
                              ) = 0
                          AND ({span_stamp} IS NULL
                               OR {span_stamp} = tupleElement(
                                   {latest_span_alias}.latest_state, 3
                               ))
                    ) AS annotation_membership
                    WHERE annotation_membership.trace_id != ''
                      AND annotation_membership.project_id != toUUID('{NIL_UUID}')
                )"""
                clauses.append(subquery)
                extra_params[label_id_key] = label_id
                extra_params[ann_org_key] = self.organization_id
                if not is_presence and not is_range:
                    extra_params[val_key] = filter_value
                idx += 1

        return clauses, extra_params


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------

_OPERATOR_SYMBOLS: dict[str, str] = {
    "less_than": "<",
    "greater_than": ">",
    "equal_to": "=",
    "not_equal_to": "!=",
    "greater_than_or_equal": ">=",
    "less_than_or_equal": "<=",
    "contains": "IN",
    "not_contains": "NOT IN",
    "str_contains": "LIKE",
    "str_not_contains": "NOT LIKE",
}

_NEGATED_TO_POSITIVE_OPERATORS: dict[str, str] = {
    "not_equal_to": "equal_to",
    "not_contains": "contains",
    "str_not_contains": "str_contains",
}


def _generate_time_buckets(
    start: datetime,
    end: datetime,
    granularity: str,
    *,
    limit: int | None = None,
) -> list[str]:
    """Generate the time bucket ISO strings covering ``[start, end)``.

    Mirrors the ClickHouse ``toStartOf*`` bucketing and the SQL's exclusive end
    so that the response includes every expected bucket — even those with no
    data (filled with null). A partial last bucket before a non-aligned end is
    kept.
    """
    buckets: list[str] = []
    if granularity == "minute":
        cur = start.replace(second=0, microsecond=0)
        delta = timedelta(minutes=1)
    elif granularity == "hour":
        cur = start.replace(minute=0, second=0, microsecond=0)
        delta = timedelta(hours=1)
    elif granularity == "week":
        # toMonday — align to Monday
        cur = start - timedelta(days=start.weekday())
        cur = cur.replace(hour=0, minute=0, second=0, microsecond=0)
        delta = timedelta(weeks=1)
    elif granularity == "month":
        cur = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        delta = None  # handled specially
    elif granularity == "year":
        cur = start.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        delta = None  # handled specially
    else:
        # Default: day
        cur = start.replace(hour=0, minute=0, second=0, microsecond=0)
        delta = timedelta(days=1)

    stop_at = limit + 1 if limit is not None else None
    if granularity == "month":
        while cur < end:
            buckets.append(cur.isoformat())
            if stop_at is not None and len(buckets) >= stop_at:
                break
            # Advance to next month
            if cur.month == 12:
                cur = cur.replace(year=cur.year + 1, month=1)
            else:
                cur = cur.replace(month=cur.month + 1)
    elif granularity == "year":
        while cur < end:
            buckets.append(cur.isoformat())
            if stop_at is not None and len(buckets) >= stop_at:
                break
            cur = cur.replace(year=cur.year + 1)
    else:
        while cur < end:
            buckets.append(cur.isoformat())
            if stop_at is not None and len(buckets) >= stop_at:
                break
            cur += delta

    return buckets


def _finite_rounded(value: Any) -> Any:
    """Round a float like the bucket values; NaN/inf (empty avg/quantile) -> None."""
    if isinstance(value, float):
        return round(value, 6) if math.isfinite(value) else None
    return value


def _finite_rank_value(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def rank_and_cap_series(
    series_data: dict[str, dict[str, Any]],
    period_values: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Order breakdown series largest first, and cap the count.

    A breakdown groups by an attribute whose distinct-value count the request
    does not bound, and every returned series carries every time bucket, so the
    response grows as ``series x buckets`` with nothing to stop it. Bound the
    published series count here.

    A series ranks by its whole-window value when the read returned a finite
    one (summed bucket averages, percentiles or distinct counts rank a series
    by how many buckets it spans), otherwise by its summed buckets.

    Returns the ordered mapping together with the number of distinct series
    before the cap, so the response can say that it was truncated.
    """
    total = len(series_data)
    # ``total`` is the key a read with no breakdown lands every row on, so an
    # unbroken-down result is one series named exactly that and there is
    # nothing to rank or cut. Test the whole key set, not membership: a
    # breakdown whose values merely *include* the string "total" (or a project
    # of that name) is a sentinel collision, and must still be capped.
    if set(series_data) == {"total"}:
        return series_data, total

    ranked = list(rank_series(series_data, period_values).items())
    return dict(ranked[: settings.DASHBOARD_BREAKDOWN_MAX_SERIES]), total


def rank_series(
    series_data: dict[str, dict[str, Any]],
    period_values: dict[str, Any] | None = None,
    last: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Order series largest first, without capping; ``last`` (if present) goes last.

    The whole-window value ranks a series when finite, otherwise its summed
    buckets do. The client keeps this order to pick its default visible series.
    """

    def rank(item: tuple[str, dict[str, Any]]) -> tuple[bool, float]:
        name, values = item
        if period_values is not None:
            period_value = _finite_rank_value(period_values.get(name))
            if period_value is not None:
                return name != last, period_value
        return name != last, float(sum(v for v in values.values() if v is not None))

    return dict(sorted(series_data.items(), key=rank, reverse=True))


def _get_operator_symbol(op: str) -> str | None:
    """Return the SQL operator symbol for a filter operator name."""
    return _OPERATOR_SYMBOLS.get(op)


def _parse_dt(val: Any) -> datetime:
    """Parse a datetime from string or return as-is with UTC timezone.

    Always returns a timezone-aware (UTC) datetime so that callers
    produce consistent isoformat strings (with ``+00:00`` suffix).
    """
    dt: datetime | None = None
    if isinstance(val, datetime):
        dt = val
    elif isinstance(val, str):
        cleaned = val.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(cleaned)
        except (ValueError, AttributeError):
            pass
        if dt is None:
            for fmt in (
                "%Y-%m-%dT%H:%M:%S.%fZ",
                "%Y-%m-%dT%H:%M:%S.%f",
                "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d",
            ):
                try:
                    dt = datetime.strptime(val, fmt)
                    break
                except ValueError:
                    continue
    if dt is None:
        return datetime.now(UTC)
    # Ensure timezone-aware (UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _coerce_filter_value(val: Any, operator: str) -> Any:
    """Coerce a filter value to the appropriate Python type for ClickHouse params."""
    if operator in ("contains", "not_contains"):
        if isinstance(val, list):
            return val
        return [val]
    if operator in ("str_contains", "str_not_contains"):
        s = str(val) if val else ""
        s = s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{s}%"
    if isinstance(val, str):
        try:
            return float(val)
        except ValueError:
            return val
    return val


def _leaf_carries_canonical_filter(filter_item: dict) -> bool:
    """True when this leaf reached the compiler through the canonical contract.

    Every dashboard query, widget query and preview request is canonicalized
    (``_canonicalize_persisted_dashboard_filter_for_read``), validated by the
    strict serializer and then adapted by ``_dashboard_filter_to_internal``,
    which attaches the validated object as ``canonical_filter``.  A leaf that
    arrives without one was assembled in-process by an internal caller, never
    by a client, so it keeps the builder's documented legacy defaults instead
    of paying a PostgreSQL round-trip inside the query compiler.
    """

    return isinstance(filter_item.get("canonical_filter"), dict)


def _filter_leaf_identity(filter_item: dict) -> tuple[str, str]:
    """Return the client-facing (column, operator) identity of one filter leaf."""

    canonical = filter_item.get("canonical_filter")
    canonical = canonical if isinstance(canonical, dict) else {}
    config = canonical.get("filter_config")
    config = config if isinstance(config, dict) else {}
    column = str(
        canonical.get("display_name")
        or filter_item.get("display_name")
        or filter_item.get("metric_name")
        or "filter"
    )
    operator = str(config.get("filter_op") or filter_item.get("operator") or "")
    return column, operator


def _eval_range_bounds(item: dict, values: Any, *, numeric: bool) -> tuple[Any, Any]:
    if not isinstance(values, list) or len(values) != 2:
        raise InvalidMetricCombinationError(
            "Eval dashboard range filters require two values"
        )
    if numeric:
        identity = _filter_leaf_identity(item)
        return (
            _coerce_numeric_filter_operand(values[0], "equal_to", *identity),
            _coerce_numeric_filter_operand(values[1], "equal_to", *identity),
        )
    return (
        _coerce_string_filter_value(values[0], "equal_to"),
        _coerce_string_filter_value(values[1], "equal_to"),
    )


def _coerce_numeric_filter_operand(
    val: Any, operator: str, column: str, public_operator: str
) -> Any:
    """Coerce one operand for a Float64 column, or reject the combination.

    ClickHouse compiles ``LIKE`` and string literals against Float64 into a
    type error, not an empty result, so a numeric column must refuse a text
    operator or a non-numeric operand while the query is still being built.
    """

    def number(value: Any) -> float:
        if isinstance(value, bool):
            raise InvalidMetricCombinationError(
                f"'{column}' holds numbers, so '{public_operator}' needs a "
                "numeric value."
            )
        try:
            result = float(value)
        except (TypeError, ValueError, OverflowError):
            raise InvalidMetricCombinationError(
                f"'{column}' holds numbers, so '{public_operator}' needs a "
                "numeric value."
            ) from None
        if not math.isfinite(result):
            raise InvalidMetricCombinationError(
                f"'{column}' holds numbers, so '{public_operator}' needs a "
                "finite numeric value."
            )
        return result

    if operator in ("str_contains", "str_not_contains"):
        raise InvalidMetricCombinationError(
            f"'{column}' holds numbers, so '{public_operator}' cannot be "
            "applied to it. Use a comparison or a range operator."
        )
    if operator in ("contains", "not_contains"):
        values = val if isinstance(val, list) else [val]
        return [number(value) for value in values]
    return number(val)


def _coerce_string_filter_value(val: Any, operator: str) -> Any:
    """Keep identifier/dimension filters typed as String.

    Numeric-looking external ids (for example a curated user id of ``"123"``)
    must not be converted to Float64: ClickHouse cannot compare that parameter
    with the String expression used by user/session/model filters.
    """

    if operator in ("contains", "not_contains"):
        values = val if isinstance(val, list) else [val]
        return [str(value) for value in values]
    if operator in ("str_contains", "str_not_contains"):
        value = str(val) if val is not None else ""
        value = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{value}%"
    return str(val)


def _coerce_pass_fail_filter_value(val: Any, operator: str) -> Any:
    """Normalize PASS_FAIL filters to the public ``Passed``/``Failed`` labels.

    The filter-values endpoint emits labels, while legacy saved widgets may
    still contain numeric or boolean 1/0 values.  Normalize both forms before
    applying the ordinary String operator coercion.
    """

    def normalize(value: Any) -> Any:
        if isinstance(value, bool):
            return "Passed" if value else "Failed"
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value == 1:
                return "Passed"
            if value == 0:
                return "Failed"
        if isinstance(value, str):
            token = value.strip().lower()
            if token in {"passed", "pass", "true", "1", "1.0"}:
                return "Passed"
            if token in {"failed", "fail", "false", "0", "0.0"}:
                return "Failed"
        return value

    normalized = (
        [normalize(item) for item in val] if isinstance(val, list) else normalize(val)
    )
    return _coerce_string_filter_value(normalized, operator)
