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

Span rows are read without ``FINAL``, as the other change-explanation reads
are, so a span deleted after it was written can still count until its parts
merge.
"""

from datetime import timedelta

from tracer.services.clickhouse.eval_logger_table import (
    eval_completed_predicate,
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    _validate_attribute_key,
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
# System metric -> the value of one span; the metric is its mean over the spans
# in each window. The series reads hourly states over whole hours, deleted
# spans included, so a split's own totals can differ slightly from it.
SPAN_VALUES = {"error_rate": "if(status = 'ERROR', 100.0, 0.0)"}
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
    LIMIT %(segment_rows)s{_BOUNDS}"""


def _params(project_id, before, after) -> dict:
    params = bounded_params(project_id, before[0], after[1])
    params["before_end"] = naive_utc(before[1])
    params["after_start"] = naive_utc(after[0])
    params["group_rows"] = MAX_GROUPS
    params["result_bytes"] = MAX_RESULT_BYTES
    params["kept_segments"] = KEPT_SEGMENTS
    params["min_units"] = MIN_UNITS
    params["segment_rows"] = MAX_SEGMENTS + 1
    return params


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
            {unit} AS unit_value, {has_value} AS own_flag, {value} AS own_seg
        FROM spans
        PREWHERE project_id = %(project_id)s
          AND start_time >= %(start)s AND start_time < %(end)s AND is_deleted = 0
        WHERE start_time < %(before_end)s OR start_time >= %(after_start)s"""
    source, set_flag, seg = f"({spans})", "own_flag", "own_seg"
    if segment_key != SERVICE_NAME:
        traces = f"""
            SELECT trace_id AS span_trace, 1 AS trace_flag,
                argMin({value}, start_time) AS trace_seg
            FROM spans
            PREWHERE project_id = %(project_id)s
              AND start_time >= %(trace_start)s AND start_time < %(end)s
              AND is_deleted = 0
            WHERE {has_value} AND trace_id != ''
            GROUP BY trace_id"""
        # A span whose trace has no value misses the join, so it is not set.
        source = f"""({spans}) AS u
        LEFT JOIN ({traces}) AS tr ON tr.span_trace = u.unit_trace"""
        set_flag = "if(own_flag, 1, trace_flag)"
        seg = "if(own_flag, own_seg, trace_seg)"
    grouped = f"""
        SELECT {set_flag} AS set_flag, {seg} AS seg,
            {_sides("unit_value", "unit_start")}
        FROM {source}
        GROUP BY set_flag, seg"""
    params = _params(project_id, before, after)
    params["trace_start"] = naive_utc(before[0] - TRACE_LOOKBACK)
    return _folded(grouped), {**params, **key_params}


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
          AND (created_at < %(before_end)s OR created_at >= %(after_start)s)"""
    traces = f"""
        SELECT trace_id AS span_trace, max({has_value}) AS trace_has_value,
            argMinIf({value}, start_time, {has_value}) AS trace_segment
        FROM spans
        PREWHERE project_id = %(project_id)s
          AND start_time >= %(trace_start)s AND start_time < %(end)s
          AND is_deleted = 0
          AND trace_id IN (SELECT trace_key FROM ({rows}))
        GROUP BY trace_id"""
    grouped = f"""
        SELECT trace_has_value AS set_flag, trace_segment AS seg,
            {_sides(unit, "e.created_at")}
        FROM ({rows}) AS e
        LEFT JOIN ({traces}) AS s ON s.span_trace = e.trace_key
        GROUP BY set_flag, seg"""
    params = _params(project_id, before, after)
    params["config_id"] = str(config_id)
    params["trace_start"] = naive_utc(before[0] - TRACE_LOOKBACK)
    return _folded(grouped), {**params, **key_params}
