"""Read-only same-days comparisons for change explanations: a metric for the
traces that ran a prompt version or model against the traces that did not.

The prompt versions and models a trace ran are the ``groupUniqArray`` of its
LLM spans, never its root span's, so an eval scored on a trace whose root is
an agent or chain span still finds the version its LLM span ran. Only spans
linked to a version (``prompt_version_id``) count: a span that names its
template and version only in its attributes adds no version to its trace,
so a version whose spans arrive unlinked can come back with an empty or
partial group. Spans are
read bounded by project and window; eval rows by one eval config and the
window. Each statement carries its own byte and result caps, and the
candidate, its peers and every bound are parameters.
"""

from datetime import timedelta

from tracer.services.clickhouse.eval_logger_table import (
    eval_completed_predicate,
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL
from tracer.services.clickhouse.v2.query_builders.why_events import (
    STATEMENT_BOUNDS,
    bounded_params,
    naive_utc,
)

PROMPT = "prompt"
MODEL = "model"
KINDS = (PROMPT, MODEL)
DAY = "day"
DIMENSIONS = (DAY, MODEL, PROMPT)
# Error rate is a mean over spans, so a gap between the groups is a part of
# its change. Cost and span count are totals and latency is a quantile.
SYSTEM_METRICS = ("error_rate",)
# An eval runs after its trace, so the trace's spans are read from this long
# before the eval window. Eval rows whose trace has no span in that range are
# in neither group, but still count in the metric's whole.
TRACE_LOOKBACK = timedelta(days=1)

_ARRAYS = {PROMPT: "prompts", MODEL: "models"}
# Each trace's set of values on a lane, as one balance level.
_SETS = {
    PROMPT: "arrayStringConcat(arraySort(prompts), ', ')",
    MODEL: "arrayStringConcat(arraySort(models), ', ')",
}
# The prompt versions and models of a trace's LLM spans, as plain strings. A
# model reads "provider/model", as the model lane names it.
_RAN = """groupUniqArrayIf(toString(assumeNotNull(prompt_version_id)),
            observation_type = 'llm' AND prompt_version_id IS NOT NULL) AS prompts,
        groupUniqArrayIf(
            CAST(if(provider != '', concat(provider, '/', model), model) AS String),
            observation_type = 'llm' AND model != '') AS models"""
# Every span of a trace, its errored spans and its cost, for the other
# measures of the same groups.
_SPAN_SUMS = """toFloat64(countIf(status = 'ERROR')) AS errored,
        toFloat64(count()) AS span_n, sum(ifNull(cost, 0)) AS cost_sum"""


def dimension_column(dimension) -> str:
    return DAY if dimension == DAY else f"{dimension}_set"


def _span_traces() -> str:
    """Error rate: per trace, 100 per errored span over all its spans, as the
    error-rate series counts every span."""
    return f"""
        SELECT toStartOfDay(min(start_time), 'UTC') AS day, {_RAN},
            countIf(status = 'ERROR') * 100.0 AS total, toFloat64(count()) AS items,
            {_SPAN_SUMS}, toUInt8(0) AS session_row
        FROM spans
        WHERE project_id = %(project_id)s
          AND start_time >= %(start)s AND start_time < %(end)s AND is_deleted = 0
        GROUP BY trace_id"""


def _eval_traces(output) -> str:
    """Eval rows -> trace -> the versions and models of the trace's LLM spans.

    Each row's newest version is kept without ``FINAL``, as the eval series
    reads it. A pass/fail row counts 100 or 0 when it completed with a
    verdict; a score row counts its score times 100. A trace with no span in
    range keeps its rows with no versions or models, so they stay in the
    metric's whole but in neither group. Rows with no trace, as a session
    eval writes, come as one row of their own (``session_row`` 1), so the
    comparison can count them and leave them out of both groups and the
    whole; every other row has ``session_row`` 0.
    """
    table, live = eval_logger_source(include_cdc_tombstone_guard=True)
    version = eval_logger_version_column(table)
    if output == PASS_FAIL:
        item = "if(output_bool = 1, 100.0, 0.0)"
        kept = f"output_bool IS NOT NULL AND ({eval_completed_predicate(table)})"
    else:
        item = "ifNull(output_float, 0) * 100"
        kept = "output_float IS NOT NULL AND isFinite(output_float)"
    return f"""
        SELECT scored.day AS day, ran.prompts AS prompts, ran.models AS models,
            scored.total AS total, scored.items AS items, ran.errored AS errored,
            ran.span_n AS span_n, ran.cost_sum AS cost_sum,
            scored.session_row AS session_row
        FROM (
            SELECT if(isNull(trace_id), '',
                    toString(assumeNotNull(trace_id))) AS trace,
                isNull(trace_id) AS session_row,
                toStartOfDay(min(created_at), 'UTC') AS day,
                sum(item) AS total, toFloat64(count()) AS items
            FROM (
                SELECT id, trace_id, created_at, {item} AS item,
                    ({kept}) AS row_kept, ({live}) AS row_live
                FROM {table}
                PREWHERE custom_eval_config_id = toUUID(%(config_id)s)
                  AND created_at >= %(start)s AND created_at < %(end)s
                ORDER BY {version} DESC
                LIMIT 1 BY id
            )
            WHERE row_live AND row_kept
            GROUP BY trace, session_row
        ) AS scored
        LEFT JOIN (
            SELECT trace_id, {_RAN},
                {_SPAN_SUMS}
            FROM spans
            WHERE project_id = %(project_id)s
              AND start_time >= %(trace_start)s AND start_time < %(end)s
              AND is_deleted = 0
            GROUP BY trace_id
        ) AS ran ON scored.trace = ran.trace_id"""


def _traces(project_id, metric, start, end, candidate) -> tuple[str, str, dict]:
    """The per-trace statement, the membership predicate and the params.

    A trace is compared when it ran the candidate or, for a prompt, another
    version of the candidate's template (``peers``); for a model, any model.
    """
    params = bounded_params(project_id, start, end)
    params["value"] = candidate["value"]
    if metric["type"] == "eval_metric":
        traces = _eval_traces(metric["output"])
        params["config_id"] = metric["id"]
        params["trace_start"] = naive_utc(start - TRACE_LOOKBACK)
    else:
        traces = _span_traces()
    if candidate["kind"] == PROMPT:
        params["peers"] = list(candidate.get("peers", ()))
        member = (
            "(has(prompts, %(value)s)"
            " OR hasAny(prompts, CAST(%(peers)s, 'Array(String)')))"
        )
    else:
        member = "notEmpty(models)"
    return traces, member, params


def compare_query(project_id, metric, start, end, candidate, dims) -> tuple[str, dict]:
    """Per UTC day, membership, side (``had``) and balance level: the traces,
    the sums a ratio of means and its trace-level variance need, and their
    spans' errors and cost. Traces in neither group (``member`` 0) come as one
    row per day, so the share of the metric that had the change has its
    whole. An eval's rows with no trace come apart (``session_row`` 1)."""
    traces, member, params = _traces(project_id, metric, start, end, candidate)
    lane = _ARRAYS[candidate["kind"]]
    sets = [dim for dim in dims if dim != DAY]
    columns = "".join(
        f"if(member, {_SETS[dim]}, '') AS {dimension_column(dim)}, " for dim in sets
    )
    keys = "".join(f", {dimension_column(dim)}" for dim in sets)
    sql = f"""
    SELECT day, {member} AS member, has({lane}, %(value)s) AS had, session_row,
        {columns}
        count() AS traces, sum(items) AS m_sum, sum(total) AS y_sum,
        sum(items * items) AS m_sq, sum(total * total) AS y_sq,
        sum(total * items) AS ym_sum, sum(errored) AS e_sum,
        sum(span_n) AS s_sum, sum(cost_sum) AS c_sum
    FROM ({traces}
    )
    GROUP BY day, member, had, session_row{keys}
    ORDER BY day{STATEMENT_BOUNDS}"""
    return sql, params
