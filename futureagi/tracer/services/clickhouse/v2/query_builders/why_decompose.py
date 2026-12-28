"""Read-only per-segment sums for splitting a metric change by segment.

One statement reads both windows. Per segment it returns, for each side, the
units the metric's mean counts and the sum and sum of squares of their values,
so the caller can merge segments and still get exact means and intervals.

A segment is one value of a string span attribute or of the service name, cut
to its first ``MAX_VALUE_CHARS`` characters. An empty value counts as no
value, and units without one come back as a row with ``has_value = 0``. The
attribute key is always a bound parameter, never part of the statement text.

However many values the key has, the read returns a bounded number of rows:
the ``KEPT_SEGMENTS`` largest segments, every segment with at least
``MIN_UNITS`` units after the change, and one row with ``rest = 1`` that
merges all the others. The sums are additive, so the totals stay exact, and a
merged segment is too small to make a split uneven. Mix and behaviour are
taken over the merged row's pooled means, so when a read merges segments they
are approximate. A read with more than ``MAX_SEGMENTS`` rows is cut off at
``MAX_SEGMENTS + 1`` for the caller to refuse.

Segment reads use the latest span version for both the observation and its
trace attribute, then apply the deletion and window predicates. A newer
version is looked for up to ``VERSION_REACH`` outside the rows a read counts.
"""

from datetime import timedelta

from tracer.services.clickhouse.eval_logger_table import (
    eval_completed_predicate,
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.query_builders.base import exact_datetime_bound_sql
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    _validate_attribute_key,
)
from tracer.services.clickhouse.query_builders.trace_usage import (
    usage_aggregate_sql,
    usage_coverage_sql,
)
from tracer.services.clickhouse.v2.query_builders.why_events import (
    STATEMENT_BOUNDS,
    bounded_params,
    naive_utc,
)

ATTRIBUTE_PREFIX = "attr:"
SERVICE_NAME = "service_name"
# Distinct segments or traces one read may group before it stops.
MAX_GROUPS = 1_000_000
# A segment value is cut to this many characters before it is grouped.
MAX_VALUE_CHARS = 256
# A segment with fewer units than this after the change cannot make a split
# uneven.
MIN_UNITS = 30
# The largest segments always kept on their own, however small.
KEPT_SEGMENTS = 200
# The most segment rows one split reads.
MAX_SEGMENTS = 1_000
MAX_RESULT_BYTES = 4 * 1024**2
# How far before the windows a trace's spans are looked for. A trace's spans
# start before its eval rows are written, and a span's trace can start before
# the span does. An eval row on a trace older than this is not set.
TRACE_LOOKBACK = timedelta(days=1)
# How far outside the rows a segment read counts it looks for a newer version
# of one of them. A version keeps its span's start time, or a corrected one
# close to it; one that moved further than this does not replace the old row.
VERSION_REACH = timedelta(days=1)
# System metric -> the value of one span; the metric is its mean over the spans
# in each window. The series reads hourly states over whole hours, deleted
# spans included, so a split's own totals can differ slightly from it.
SPAN_VALUES = {"error_rate": "if(status = 'ERROR', 100.0, 0.0)"}
# The system metric whose change splits into tokens per trace and price per
# token instead of by segment.
COST_METRIC = "cost"
# Eval output type -> (the value of one eval row, the rows the mean counts),
# as in the series' pass rate and mean score.
EVAL_VALUES = {
    PASS_FAIL: (
        "if(output_bool = 1, 100.0, 0.0)",
        "output_bool IS NOT NULL AND row_completed",
    ),
    # Counted rows all have a finite score, so the sums are numbers.
    SCORE: (
        "assumeNotNull(output_float) * 100",
        "output_float IS NOT NULL AND isFinite(output_float)",
    ),
}

_BOUNDS = (
    STATEMENT_BOUNDS
    + """,
        max_result_bytes = %(result_bytes)s,
        max_rows_to_group_by = %(group_rows)s, group_by_overflow_mode = 'throw'"""
)


def segment_columns(segment_key: str) -> tuple[str, str, dict]:
    """``(value, has value, params)`` for ``service_name`` or ``attr:<key>``.

    The key must pass the span-attribute filters' key check, and it is bound
    as data. Any other segment key raises ``ValueError``. An empty value, like
    a missing one, has no value.
    """
    cut = {"value_chars": MAX_VALUE_CHARS}
    if segment_key == SERVICE_NAME:
        return (
            "substringUTF8(service_name, 1, %(value_chars)s)",
            "service_name != ''",
            cut,
        )
    if not segment_key.startswith(ATTRIBUTE_PREFIX):
        raise ValueError("Unknown segment key.")
    key = _validate_attribute_key(segment_key[len(ATTRIBUTE_PREFIX) :])
    return (
        "substringUTF8(attrs_string[%(attribute_key)s], 1, %(value_chars)s)",
        "attrs_string[%(attribute_key)s] != ''",
        {**cut, "attribute_key": key},
    )


def _sides(value: str, at: str) -> str:
    before = f"{at} < %(before_end)s"
    after = f"{at} >= %(after_start)s"
    return f"""countIf({before}) AS c0, sumIf({value}, {before}) AS t0,
        sumIf(pow({value}, 2), {before}) AS sq0,
        countIf({after}) AS c1, sumIf({value}, {after}) AS t1,
        sumIf(pow({value}, 2), {after}) AS sq1"""


def _folded(grouped: str) -> str:
    """The rows of ``grouped``, one per segment, with the segments past the
    largest few that are too small to make a split uneven merged into one
    ``rest`` row. The largest come first, and rows of the same size in a fixed
    order, so the rows read do not change between reads of the same data."""
    return f"""
    SELECT (seg_rank > %(kept_segments)s AND c1 < %(min_units)s) AS rest,
        if(rest, 0, set_flag) AS has_value, if(rest, '', seg) AS segment,
        sum(c0) AS n0, sum(t0) AS s0, sum(sq0) AS q0,
        sum(c1) AS n1, sum(t1) AS s1, sum(sq1) AS q1
    FROM (
        SELECT set_flag, seg, c0, t0, sq0, c1, t1, sq1,
            row_number() OVER (ORDER BY c0 + c1 DESC, set_flag, seg) AS seg_rank
        FROM ({grouped})
    )
    GROUP BY rest, has_value, segment
    ORDER BY n0 + n1 DESC, rest, has_value, segment
    LIMIT %(segment_rows)s{_BOUNDS},
        max_rows_in_set = %(group_rows)s, set_overflow_mode = 'throw'
    """  # noqa: S608 - fragments built in code; values are bound


def _params(project_id, before, after) -> dict:
    params = bounded_params(project_id, before[0], after[1])
    params["before_end"] = naive_utc(before[1])
    params["after_start"] = naive_utc(after[0])
    params["group_rows"] = MAX_GROUPS
    params["result_bytes"] = MAX_RESULT_BYTES
    params["kept_segments"] = KEPT_SEGMENTS
    params["min_units"] = MIN_UNITS
    params["segment_rows"] = MAX_SEGMENTS + 1
    trace_start = before[0] - TRACE_LOOKBACK
    params["trace_start"] = naive_utc(trace_start)
    params["start_reach"] = naive_utc(before[0] - VERSION_REACH)
    params["trace_start_reach"] = naive_utc(trace_start - VERSION_REACH)
    params["end_reach"] = naive_utc(after[1] + VERSION_REACH)
    return params


def _latest_spans(value, has_value, start, trace_filter=""):
    # Out-of-window versions can supersede a window row, but need no payload.
    # Sort versions together rather than building a set of all span identities.
    # Only VERSION_REACH either side is read for them: a project's whole
    # history would pass the read's byte cap however short the window is.
    window = f"start_time >= %({start})s AND start_time < %(end)s"
    nearby = f"start_time >= %({start}_reach)s AND start_time < %(end_reach)s"
    project = f"project_id = %(project_id)s {trace_filter}"
    return f"""
        SELECT trace_id, start_time, status, own_seg, own_flag
        FROM (
            SELECT *, row_number() OVER (
                PARTITION BY trace_id, id ORDER BY _version DESC
            ) AS version_rank
            FROM (
                SELECT trace_id, id, _version, start_time, status, is_deleted,
                    {value} AS own_seg, {has_value} AS own_flag
                FROM spans PREWHERE {project} AND {window}
                UNION ALL
                SELECT trace_id, id, _version, start_time, '' AS status,
                    1 AS is_deleted, '' AS own_seg, 0 AS own_flag
                FROM spans PREWHERE {project} AND {nearby} AND NOT ({window})
            )
        )
        WHERE version_rank = 1 AND is_deleted = 0
    """  # noqa: S608 - fragments built in code; values are bound


def span_segments_query(
    project_id, metric, before, after, segment_key
) -> tuple[str, dict]:
    """Per segment, the project's spans in each window and the sums of one
    span's value. ``before`` and ``after`` are ``(start, end)``, the first
    ending no later than the second starts. The units are spans.

    A span takes its own value of an attribute, and without one the value of
    the earliest span of its trace that has one, so an attribute sent on the
    root span only still segments the child spans where errors happen. The
    service name is on every span, so a span always takes its own.

    The attribute map is read for every span in the windows, since a span
    without the key still counts as not set, and again for the traces that
    carry the key, grouped one row per trace up to ``MAX_GROUPS``. On a very
    busy project either can reach its cap, and the split then answers as too
    large to read.
    """
    value, has_value, key_params = segment_columns(segment_key)
    unit = SPAN_VALUES[metric]
    spans = f"""
        SELECT trace_id AS unit_trace, start_time AS unit_start,
            {unit} AS unit_value, own_flag, own_seg
        FROM ({_latest_spans(value, has_value, "start")})
        WHERE start_time < %(before_end)s OR start_time >= %(after_start)s
    """  # noqa: S608 - fragments built in code; values are bound
    source, set_flag, seg = f"({spans})", "own_flag", "own_seg"
    if segment_key != SERVICE_NAME:
        traces = f"""
            SELECT trace_id AS span_trace, 1 AS trace_flag,
                argMin(own_seg, start_time) AS trace_seg
            FROM ({_latest_spans(value, has_value, "trace_start")})
            WHERE own_flag AND trace_id != ''
            GROUP BY trace_id
        """  # noqa: S608 - fragments built in code; values are bound
        # A span whose trace has no value misses the join, so it is not set.
        source = f"""({spans}) AS u
        LEFT JOIN ({traces}) AS tr ON tr.span_trace = u.unit_trace"""
        set_flag = "if(own_flag, 1, trace_flag)"
        seg = "if(own_flag, own_seg, trace_seg)"
    grouped = f"""
        SELECT {set_flag} AS set_flag, {seg} AS seg,
            {_sides("unit_value", "unit_start")}
        FROM {source}
        GROUP BY set_flag, seg
    """  # noqa: S608 - fragments built in code; values are bound
    params = _params(project_id, before, after)
    return _folded(grouped), {**params, **key_params}


def cost_factors_query(project_id, before, after) -> tuple[str, dict]:
    """The project's traces in each window and the sums of their cost and of
    their prompt and completion tokens, so a change in cost per trace splits
    into tokens per trace and price per token. ``before`` and ``after`` are
    ``(start, end)``, the first ending no later than the second starts. Every
    bound keeps its fractional seconds.

    A trace counts once, in the window its earliest root span starts in, and
    its cost and tokens count with it on that side, so a run that crosses the
    change is charged to the run, not split across it. Its spans count from
    the start of the windows to their end, gap included; a span outside that
    range, or a trace whose root starts outside both windows, counts nowhere.

    Each physical span, keyed as the table replaces it, keeps its newest
    version, and only then is it held to the windows and left out when that
    version is deleted, so a correction never brings back the version it
    replaced. The storage hours the windows touch are read to find them.
    Spans without a trace are left out, and a missing cost or token count is
    zero. A summary span proven to repeat its calls' usage is left out, as in
    the trace's own cost, and independent calls still add up. ``u0`` and
    ``u1`` count the traces on each side with usage of unknown price, whose
    cost is not known. Spans are sorted to keep their newest versions and
    grouped one row per trace up to ``MAX_GROUPS``, so on a very busy project
    the read reaches a limit and answers as too large to read.
    """
    params = bounded_params(project_id, before[0], after[1])
    params["before_end"] = naive_utc(before[1])
    params["after_start"] = naive_utc(after[0])
    params["start_hour"] = params["start"].replace(minute=0, second=0, microsecond=0)
    params["group_rows"] = MAX_GROUPS
    params["result_bytes"] = MAX_RESULT_BYTES
    start, before_end, after_start, end = [
        exact_datetime_bound_sql(params, name)
        for name in ("start", "before_end", "after_start", "end")
    ]
    coverage = usage_coverage_sql(attrs="attrs_string", include_summary=True)
    usage = usage_aggregate_sql(
        prefix="latest_", coverage="latest_usage_coverage", materialized=True
    )
    sql = f"""
    SELECT countIf(side = 0) AS n0, sumIf(trace_cost, side = 0) AS s0,
        sumIf(trace_tokens, side = 0) AS k0, countIf(side = 0 AND cost_unknown) AS u0,
        countIf(side = 1) AS n1, sumIf(trace_cost, side = 1) AS s1,
        sumIf(trace_tokens, side = 1) AS k1, countIf(side = 1 AND cost_unknown) AS u1
    FROM (
        SELECT if(root_start < {before_end}, 0, 1) AS side,
            trace_usage.1 AS cost_unknown, ifNull(trace_usage.2, 0) AS trace_cost,
            trace_usage.4 + trace_usage.5 AS trace_tokens
        FROM (
            SELECT trace_id,
                countIf(latest_parent_span_id = '') > 0 AS has_root,
                minIf(latest_start_time, latest_parent_span_id = '') AS root_start,
                {usage}
            FROM (
                SELECT trace_id, id AS latest_id,
                    ifNull(parent_span_id, '') AS latest_parent_span_id,
                    name AS latest_name,
                    observation_type AS latest_observation_type,
                    ifNull(cost, 0) AS latest_cost,
                    ifNull(total_tokens, 0) AS latest_total_tokens,
                    ifNull(prompt_tokens, 0) AS latest_prompt_tokens,
                    ifNull(completion_tokens, 0) AS latest_completion_tokens,
                    {coverage} AS latest_usage_coverage,
                    start_time AS latest_start_time, is_deleted AS latest_is_deleted
                FROM spans
                PREWHERE project_id = %(project_id)s
                  AND toStartOfHour(start_time) >= %(start_hour)s
                  AND toStartOfHour(start_time) < {end}
                ORDER BY _version DESC
                LIMIT 1 BY observation_type, service_name, toStartOfHour(start_time), trace_id, id
            )
            WHERE latest_is_deleted = 0 AND trace_id != ''
              AND latest_start_time >= {start} AND latest_start_time < {end}
            GROUP BY trace_id
            HAVING has_root
              AND (root_start < {before_end} OR root_start >= {after_start})
        ) AS cost_traces
        ARRAY JOIN trace_usage_metrics AS trace_usage
    ){_BOUNDS}"""  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def eval_segments_query(
    project_id, config_id, output, before, after, segment_key
) -> tuple[str, dict]:
    """Per segment, the eval rows of one config that the mean counts in each
    window and the sums of their values.

    Each row keeps its newest version without ``FINAL``, as the series does.
    It takes its segment from its trace: the earliest span of the trace in the
    project that has a value, so the root span need not carry it. PREWHERE
    narrows the spans read to the project, the windows and the traces of those
    rows before the attribute map is read. A row whose trace has no such span
    is not set.
    """
    value, has_value, key_params = segment_columns(segment_key)
    unit, counted = EVAL_VALUES[output]
    table, live = eval_logger_source(include_cdc_tombstone_guard=True)
    completed = eval_completed_predicate(table)
    version = eval_logger_version_column(table)
    rows = f"""
        SELECT toString(trace_id) AS trace_key, created_at, output_bool,
            output_float
        FROM (
            SELECT id, trace_id, created_at, output_bool, output_float,
                ({live}) AS row_live, ({completed}) AS row_completed
            FROM {table}
            PREWHERE custom_eval_config_id = toUUID(%(config_id)s)
              AND created_at >= %(start)s AND created_at < %(end)s
            ORDER BY {version} DESC
            LIMIT 1 BY id
        )
        WHERE row_live AND {counted}
          AND (created_at < %(before_end)s OR created_at >= %(after_start)s)
    """  # noqa: S608 - fragments built in code; values are bound
    trace_filter = f"""AND trace_id IN (SELECT trace_key
        FROM ({rows}))"""  # noqa: S608 - fragments built in code; values are bound
    traces = f"""
        SELECT trace_id AS span_trace, max(own_flag) AS trace_has_value,
            argMinIf(own_seg, start_time, own_flag) AS trace_segment
        FROM ({_latest_spans(value, has_value, "trace_start", trace_filter)})
        GROUP BY trace_id"""  # noqa: S608 - fragments built in code; values are bound
    grouped = f"""
        SELECT trace_has_value AS set_flag, trace_segment AS seg,
            {_sides(unit, "e.created_at")}
        FROM ({rows}) AS e
        LEFT JOIN ({traces}) AS s ON s.span_trace = e.trace_key
        GROUP BY set_flag, seg
    """  # noqa: S608 - fragments built in code; values are bound
    params = _params(project_id, before, after)
    params["config_id"] = str(config_id)
    return _folded(grouped), {**params, **key_params}
