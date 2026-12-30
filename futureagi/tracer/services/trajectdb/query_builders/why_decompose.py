"""Read-only per-segment sums for splitting a metric change by segment.

One statement reads both windows. Per segment it returns, for each side, the
units the metric's mean counts and the sum and sum of squares of their values,
so the caller can merge segments and still get exact means and intervals.

A segment is one value of a span attribute or of the service name, cut to its
first ``MAX_VALUE_CHARS`` characters. An empty value counts as no value, and
units without one come back as a row with ``has_value = 0``. The attribute key
is always a bound parameter, never part of the statement text.

However many values the key has, the read returns a bounded number of rows:
the ``KEPT_SEGMENTS`` largest segments, every segment with at least
``MIN_UNITS`` units after the change, and one row with ``rest = 1`` that
merges all the others. The sums are additive, so the totals stay exact, and a
merged segment is too small to make a split uneven. Mix and behaviour are
taken over the merged row's pooled means, so when a read merges segments they
are approximate. A read with more than ``MAX_SEGMENTS`` rows is cut off at
``MAX_SEGMENTS + 1`` for the caller to refuse.

Also the usage of a trace (``usage_ctes``), which ``why_compare`` shares.
"""

from __future__ import annotations

from datetime import timedelta

from tracer.services.trajectdb.query_builders.why_events import (
    EVAL_COUNTED,
    EVAL_ROW_VALUES,
    IS_LLM,
    Params,
    Statement,
    bounded_params,
    eval_rows_sql,
    eval_window_sql,
    span_scope_sql,
    text_attribute_sql,
    to_ns,
)
from tracer.services.trajectdb.query_builders.why_series import (
    ATTRIBUTE_PREFIX,
    SERVICE_NAME,
    validate_attribute_key,
)

# A segment value is cut to this many characters before it is grouped.
MAX_VALUE_CHARS = 256
# A segment with fewer units than this after the change cannot make a split
# uneven.
MIN_UNITS = 30
# The largest segments always kept on their own, however small.
KEPT_SEGMENTS = 200
# The most segment rows one split reads.
MAX_SEGMENTS = 1_000
# How far before the windows a trace's spans are looked for. A trace's spans
# start before its eval rows are written, and a span's trace can start before
# the span does. An eval row on a trace older than this is not set.
TRACE_LOOKBACK = timedelta(days=1)
# System metric -> the value of one span; the metric is its mean over the spans
# in each window.
SPAN_VALUES = {"error_rate": "if(status = 'ERROR', 100.0, 0.0)"}
# The system metric whose change splits into tokens per trace and price per
# token instead of by segment.
COST_METRIC = "cost"
# The span an old Pydantic AI integration writes around one agent run.
SUMMARY_NAME = "pydantic_ai.agent.run"


# -- one trace's usage --------------------------------------------------------------

_USES = "(cost_usd != 0 OR input_tokens > 0 OR output_tokens > 0 OR cost_unknown = 1)"
_CONTRIBUTION = "ifNull(toString(attributes['fi.usage.contribution']), '')"
_OPERATION = "ifNull(toString(attributes['gen_ai.operation.name']), '')"
_SCOPE = "ifNull(toString(attributes['fi.usage.scope']), '')"
# The columns of the relation ``live`` that ``usage_ctes`` reads. An attribute
# costs a lookup in the span's JSON, so only spans that used something pay it.
USAGE_COLUMNS = f"""trace_id, span_id, start_ns, ifNull(parent_span_id, '') AS parent,
            if({IS_LLM}, 1, 0) AS is_llm, toFloat64(cost_usd) AS cost,
            input_tokens, output_tokens,
            if({_USES}, if({_CONTRIBUTION} = 'none', 1, 0), 0) AS nonadditive,
            if({IS_LLM} OR NOT {_USES}, 0, multiIf(name = '{SUMMARY_NAME}', 1,
                {_CONTRIBUTION} = 'none', 0, {_OPERATION} = 'invoke_agent', 2, 0))
                AS wrapper,
            if(cost_unknown = 1 AND (input_tokens > 0 OR output_tokens > 0
                OR {IS_LLM} OR {_SCOPE} = 'turn'), 1, 0) AS unpriced"""


def _bind(name: str, value: str, body: str) -> str:
    """``body`` with ``name`` bound to ``value``, which is computed once."""
    return f"arrayMap({name} -> {body}, [{value}])[1]"


def _repeats_sql(children: str) -> str:
    """Whether the wrapper ``s`` holds exactly the usage of ``children``."""
    cost, given = "tupleElement(s, 5)", "arraySum(c -> tupleElement(c, 5), under)"
    equal = " AND ".join(
        f"tupleElement(s, {i}) = arraySum(c -> tupleElement(c, {i}), under)"
        for i in (6, 7)
    )
    return _bind(
        "under",
        children,
        f"(notEmpty(under) AND {equal} AND abs({cost} - {given}) "
        f"<= greatest(abs({cost}) * 1e-9, 1e-18))",
    )


def _repeated_ids_sql() -> str:
    """The wrapper spans of one trace that repeat the usage of spans below."""
    spans = (
        "groupArray(tuple(span_id, parent, wrapper, is_llm, cost, "
        "input_tokens, output_tokens))"
    )
    # Only a span that is some span's parent can lead further down.
    parents = _bind(
        "parent_ids",
        "arrayDistinct(arrayMap(c -> tupleElement(c, 2), usage_spans))",
        "arrayFilter(c -> indexOf(parent_ids, tupleElement(c, 1)) > 0, usage_spans)",
    )
    next_ids = (
        "arrayMap(c -> tupleElement(c, 1), arrayFilter(c -> "
        "indexOf(tupleElement(state, 2), tupleElement(c, 2)) > 0 "
        "AND indexOf(tupleElement(state, 1), tupleElement(c, 1)) = 0, "
        "if(empty(tupleElement(state, 2)), [], usage_parents)))"
    )
    step = _bind(
        "next_ids",
        next_ids,
        "tuple(arrayConcat(tupleElement(state, 1), next_ids), next_ids)",
    )
    reached = _bind(
        "usage_parents",
        parents,
        f"tupleElement(arrayFold((state, hop) -> {step}, range(length(usage_parents)), "
        "tuple([tupleElement(s, 1)], [tupleElement(s, 1)])), 1)",
    )
    called = _bind(
        "reached_ids",
        reached,
        "arrayFilter(c -> tupleElement(c, 4) = 1 "
        "AND tupleElement(c, 1) != tupleElement(s, 1) "
        "AND indexOf(reached_ids, tupleElement(c, 2)) > 0, usage_spans)",
    )
    children = "arrayFilter(c -> tupleElement(c, 2) = tupleElement(s, 1), usage_spans)"
    repeated = (
        "arrayMap(s -> tupleElement(s, 1), arrayFilter(s -> if(tupleElement(s, 3) = 1, "
        f"{_repeats_sql(children)}, {_repeats_sql(called)}), "
        "arrayFilter(s -> tupleElement(s, 3) > 0, usage_spans)))"
    )
    return _bind("usage_spans", spans, repeated)


def usage_ctes() -> str:
    """CTEs that end in ``trace_usage``: per trace of the CTE ``live``
    (``USAGE_COLUMNS``) whether its cost is unknown (``cost_unknown``), and its
    ``used_cost``, ``used_input`` and ``used_output``. A trace of which no span
    counts has no row.

    A span that wraps other spans may repeat what they used. It is left out
    when it says so (``fi.usage.contribution`` 'none'), or when it is proven to:
    a Pydantic AI run whose tokens and cost equal those of its direct children,
    or an ``invoke_agent`` span whose tokens and cost equal those of all LLM
    spans under it, however deep. Any other span adds up, unequal wrappers and
    independent calls included. The cost is unknown when a counted span that
    used something has no known price.

    The proof runs only over the traces that have a wrapper. It goes down one
    level per step over the spans that are parents, and never back to a span it
    has seen, so a cycle ends.
    """
    return f"""wrapped AS (
        SELECT trace_id AS wrapped_trace FROM live WHERE wrapper > 0
        GROUP BY wrapped_trace
    ), repeats AS (
        SELECT repeat_trace, arrayJoin(repeated_ids) AS repeat_span FROM (
            SELECT trace_id AS repeat_trace, {_repeated_ids_sql()} AS repeated_ids
            FROM (
                SELECT live.trace_id AS trace_id, live.span_id AS span_id,
                    live.parent AS parent, live.wrapper AS wrapper,
                    live.is_llm AS is_llm, live.cost AS cost,
                    live.input_tokens AS input_tokens,
                    live.output_tokens AS output_tokens
                FROM live
                INNER JOIN wrapped ON wrapped.wrapped_trace = live.trace_id
            ) AS wrapped_spans
            GROUP BY repeat_trace
        ) AS proven
    ), trace_usage AS (
        SELECT used_trace, max(unpriced) AS cost_unknown, sum(cost) AS used_cost,
            sum(input_tokens) AS used_input, sum(output_tokens) AS used_output
        FROM (
            SELECT live.trace_id AS used_trace, live.unpriced AS unpriced,
                live.cost AS cost, live.input_tokens AS input_tokens,
                live.output_tokens AS output_tokens
            FROM live
            LEFT ANTI JOIN repeats ON repeats.repeat_trace = live.trace_id
                AND repeats.repeat_span = live.span_id
            WHERE live.nonadditive = 0
        ) AS counted
        GROUP BY used_trace
    )"""  # noqa: S608 - fragments built in code; values are bound


# -- segments -----------------------------------------------------------------------


def segment_columns(segment_key: str) -> tuple[str, str, Params]:
    """``(value, has value, params)`` for ``service_name`` or ``attr:<key>``.

    The key must pass the span-attribute filters' key check, and it is bound
    as data. Any other segment key raises ``ValueError``. An empty value, like
    a missing one, has no value.
    """
    params: Params = {"value_chars": MAX_VALUE_CHARS}
    if segment_key == SERVICE_NAME:
        value = "ifNull(service_name, '')"
    elif segment_key.startswith(ATTRIBUTE_PREFIX):
        value = text_attribute_sql("attribute_key")
        key = validate_attribute_key(segment_key[len(ATTRIBUTE_PREFIX) :])
        params["attribute_key"] = key
    else:
        raise ValueError("Unknown segment key.")
    return (
        f"substringUTF8({value}, 1, {{value_chars:UInt64}})",
        f"{value} != ''",
        params,
    )


def _sides(value: str, at: str) -> str:
    before = f"{at} < {{before_end_ns:Int64}}"
    after = f"{at} >= {{after_start_ns:Int64}}"
    return f"""countIf({before}) AS c0, sumIf({value}, {before}) AS t0,
        sumIf({value} * {value}, {before}) AS sq0,
        countIf({after}) AS c1, sumIf({value}, {after}) AS t1,
        sumIf({value} * {value}, {after}) AS sq1"""


def _folded(ctes: str, grouped: str) -> str:
    """The rows of ``grouped``, one per segment, with the segments past the
    largest few that are too small to make a split uneven merged into one
    ``rest`` row. The largest come first, and rows of the same size in a fixed
    order, so the rows read do not change between reads of the same data."""
    return f"""
    {ctes}
    SELECT rest, has_value, segment,
        sum(c0) AS n0, sum(t0) AS s0, sum(sq0) AS q0,
        sum(c1) AS n1, sum(t1) AS s1, sum(sq1) AS q1
    FROM (
        SELECT merged AS rest, if(merged = 1, 0, set_flag) AS has_value,
            if(merged = 1, '', seg) AS segment, c0, t0, sq0, c1, t1, sq1
        FROM (
            SELECT set_flag, seg, c0, t0, sq0, c1, t1, sq1,
                if(seg_rank > {{kept_segments:UInt64}}
                    AND c1 < {{min_units:UInt64}}, 1, 0) AS merged
            FROM (
                SELECT set_flag, seg, c0, t0, sq0, c1, t1, sq1,
                    row_number() OVER (ORDER BY both DESC, set_flag, seg)
                        AS seg_rank
                FROM (
                    SELECT *, c0 + c1 AS both FROM ({grouped}) AS sided
                ) AS sized
            ) AS placed
        ) AS judged
    ) AS folded
    GROUP BY rest, has_value, segment
    ORDER BY n0 + n1 DESC, rest, has_value, segment
    LIMIT {{segment_rows:UInt64}}
    """  # noqa: S608 - fragments built in code; values are bound


def _params(project_id, before, after) -> Params:
    params = bounded_params(project_id, before[0], after[1])
    params.pop("result_rows")
    params["before_end_ns"] = to_ns(before[1])
    params["after_start_ns"] = to_ns(after[0])
    return params


def _segment_params(project_id, before, after) -> Params:
    params = _params(project_id, before, after)
    params["kept_segments"] = KEPT_SEGMENTS
    params["min_units"] = MIN_UNITS
    params["segment_rows"] = MAX_SEGMENTS + 1
    params["trace_start_ns"] = to_ns(before[0] - TRACE_LOOKBACK)
    return params


def _segment_ctes(value: str, has_value: str) -> str:
    """``valued``, every span from the lookback on with its own segment, and
    ``traced``, per trace that has a value that of its earliest span with one."""
    return f"""WITH valued AS (
        SELECT trace_id, span_id, start_ns, status,
            if({has_value}, 1, 0) AS own_flag, {value} AS own_seg
        FROM spans
        WHERE {span_scope_sql("trace_start_ns")}
    ), traced AS (
        SELECT trace_id AS span_trace,
            argMin(own_seg, tuple(start_ns, span_id)) AS trace_seg
        FROM valued
        WHERE own_flag = 1 AND trace_id != ''
        GROUP BY span_trace
    )"""  # noqa: S608 - fragments built in code; values are bound


_IN_A_WINDOW = """start_ns >= {start_ns:Int64}
              AND (start_ns < {before_end_ns:Int64}
                OR start_ns >= {after_start_ns:Int64})"""


def span_segments_query(project_id, metric, before, after, segment_key) -> Statement:
    """Per segment, the project's spans in each window and the sums of one
    span's value. ``before`` and ``after`` are ``(start, end)``, the first
    ending no later than the second starts. The units are spans.

    A span takes its own value of an attribute, and without one the value of
    the earliest span of its trace that has one, so an attribute sent on the
    root span only still segments the child spans where errors happen. The
    service name is on every span, so a span always takes its own.
    """
    value, has_value, key_params = segment_columns(segment_key)
    unit, params = SPAN_VALUES[metric], _segment_params(project_id, before, after)
    if segment_key == SERVICE_NAME:
        ctes = ""
        source = f"""
            SELECT if({has_value}, 1, 0) AS set_flag, {value} AS seg,
                start_ns AS unit_start, {unit} AS unit_value
            FROM spans
            WHERE {span_scope_sql()} AND {_IN_A_WINDOW}"""  # noqa: S608
    else:
        ctes = _segment_ctes(value, has_value)
        # A span whose trace has no value misses the join, so it is not set.
        source = f"""
            SELECT if(u.own_flag = 1 OR traced.trace_seg IS NOT NULL, 1, 0)
                    AS set_flag,
                if(u.own_flag = 1, u.own_seg, ifNull(traced.trace_seg, '')) AS seg,
                u.start_ns AS unit_start, u.unit_value AS unit_value
            FROM (
                SELECT trace_id, start_ns, own_flag, own_seg, {unit} AS unit_value
                FROM valued WHERE {_IN_A_WINDOW}
            ) AS u
            LEFT JOIN traced ON traced.span_trace = u.trace_id"""  # noqa: S608
    grouped = f"""
        SELECT set_flag, seg, {_sides("unit_value", "unit_start")}
        FROM ({source}) AS units
        GROUP BY set_flag, seg
    """  # noqa: S608 - fragments built in code; values are bound
    return _folded(ctes, grouped), {**params, **key_params}


def eval_segments_query(
    project_id, config_id, output, before, after, segment_key
) -> Statement:
    """Per segment, the eval rows of one config that the mean counts in each
    window and the sums of their values.

    A row takes its segment from its trace: the earliest span of the trace in
    the project that has a value, so the root span need not carry it. A row
    whose trace has no such span is not set.
    """
    value, has_value, key_params = segment_columns(segment_key)
    grouped = f"""
        SELECT set_flag, seg, {_sides("item", "created_ns")}
        FROM (
            SELECT if(traced.trace_seg IS NOT NULL, 1, 0) AS set_flag,
                ifNull(traced.trace_seg, '') AS seg, e.created_ns AS created_ns,
                e.item AS item
            FROM (
                SELECT eval_trace, created_ns, {EVAL_ROW_VALUES[output]} AS item
                FROM {eval_rows_sql(eval_window_sql())} AS scored
                WHERE {EVAL_COUNTED[output]}
                  AND (created_ns < {{before_end_ns:Int64}}
                    OR created_ns >= {{after_start_ns:Int64}})
            ) AS e
            LEFT JOIN traced ON traced.span_trace = e.eval_trace
        ) AS units
        GROUP BY set_flag, seg
    """  # noqa: S608 - fragments built in code; values are bound
    params = _segment_params(project_id, before, after)
    params["config_id"] = str(config_id)
    ctes = _segment_ctes(value, has_value)
    return _folded(ctes, grouped), {**params, **key_params}


# -- cost ---------------------------------------------------------------------------


def cost_factors_query(project_id, before, after) -> Statement:
    """The project's traces in each window and the sums of their cost and of
    their prompt and completion tokens, so a change in cost per trace splits
    into tokens per trace and price per token. ``before`` and ``after`` are
    ``(start, end)``, the first ending no later than the second starts.

    A trace counts once, in the window its earliest root span starts in, and
    its cost and tokens count with it on that side, so a run that crosses the
    change is charged to the run, not split across it. Its spans count from
    the start of the windows to their end, gap included; a span outside that
    range, or a trace whose root starts outside both windows, counts nowhere.

    Usage is counted by ``usage_ctes``. ``u0`` and ``u1`` count the traces on
    each side with usage of unknown price, whose cost is left out.
    """
    sql = f"""
    WITH live AS (
        SELECT {USAGE_COLUMNS}
        FROM spans
        WHERE {span_scope_sql()} AND trace_id != ''
    ), {usage_ctes()}, roots AS (
        SELECT trace_id, min(start_ns) AS root_start FROM live
        WHERE parent = '' GROUP BY trace_id
    )
    SELECT countIf(side = 0) AS n0, sumIf(trace_cost, side = 0) AS s0,
        sumIf(trace_tokens, side = 0) AS k0,
        countIf(side = 0 AND unknown = 1) AS u0,
        countIf(side = 1) AS n1, sumIf(trace_cost, side = 1) AS s1,
        sumIf(trace_tokens, side = 1) AS k1,
        countIf(side = 1 AND unknown = 1) AS u1
    FROM (
        SELECT if(roots.root_start < {{before_end_ns:Int64}}, 0, 1) AS side,
            ifNull(trace_usage.cost_unknown, 0) AS unknown,
            if(ifNull(trace_usage.cost_unknown, 0) = 1, 0.0,
                ifNull(trace_usage.used_cost, 0.0)) AS trace_cost,
            ifNull(trace_usage.used_input, 0) + ifNull(trace_usage.used_output, 0)
                AS trace_tokens
        FROM roots
        LEFT JOIN trace_usage ON trace_usage.used_trace = roots.trace_id
        WHERE roots.root_start < {{before_end_ns:Int64}}
           OR roots.root_start >= {{after_start_ns:Int64}}
    ) AS cost_traces
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, _params(project_id, before, after)


__all__ = [
    "ATTRIBUTE_PREFIX",
    "COST_METRIC",
    "KEPT_SEGMENTS",
    "MAX_SEGMENTS",
    "MAX_VALUE_CHARS",
    "MIN_UNITS",
    "SERVICE_NAME",
    "SPAN_VALUES",
    "TRACE_LOOKBACK",
    "USAGE_COLUMNS",
    "cost_factors_query",
    "eval_segments_query",
    "segment_columns",
    "span_segments_query",
    "usage_ctes",
]
