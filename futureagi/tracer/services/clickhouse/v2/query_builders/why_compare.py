"""Read-only same-days comparisons for change explanations: a metric for the
traces that ran a prompt version or model against the traces that did not.

The prompt versions and models a trace ran are the ``groupUniqArray`` of its
LLM spans, never its root span's, so an eval scored on a trace whose root is
an agent or chain span still finds the version its LLM span ran. Only spans
linked to a version (``prompt_version_id``) count: a span that names its
template and version only in its attributes adds no version to its trace,
so a version whose spans arrive unlinked can come back with an empty or
partial group. Reads are bounded by project and the window's hours. Membership
and supplementary measures use the newest live span versions in the window.
The explained error rate counts the same stored rows as its series; eval
rows are read by one eval config and the window. The hourly control
observations use only the newest live spans or scored eval rows, at the time
of each observation. Each statement carries its own byte and result caps, and
the candidate, its peers and every bound are parameters.
"""

from datetime import timedelta

from tracer.services.clickhouse.eval_logger_table import (
    eval_completed_predicate,
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.query_builders.trace_usage import usage_aggregate_sql
from tracer.services.clickhouse.v2.query_builders.why_events import (
    STATEMENT_BOUNDS,
    bounded_params,
    naive_utc,
    ran_models,
)
from tracer.services.clickhouse.v2.query_builders.why_series import (
    EVAL_COUNTED,
    EVAL_ROW_VALUES,
)

PROMPT = "prompt"
MODEL = "model"
# A release, by the name the spans' ``release`` column holds (written from
# ``service.version``, ``release`` or ``langfuse.release``). Every span of a
# trace names it, not only its LLM spans.
RELEASE = "release"
KINDS = (PROMPT, MODEL, RELEASE)
# Read ceiling of a comparison by prompt version or model. It reads about 350
# bytes per span of the window, several times what one lane's ramp reads, so
# this covers about 11 million spans. A release keeps the lanes' ceiling.
COMPARE_READ_BYTES = 4 * 1024**3
MAX_SIDE_LEVELS = 10
DAY = "day"
DIMENSIONS = (DAY, MODEL, PROMPT)
# Error rate is a mean over spans, so a gap between the groups is a part of
# its change. Cost and span count are totals and latency is a quantile.
SYSTEM_METRICS = ("error_rate",)
# An eval runs after its trace, so the trace's spans are read from this long
# before the eval window. Eval rows whose trace has no span in that range are
# in neither group, but still count in the metric's whole.
TRACE_LOOKBACK = timedelta(days=1)

_ARRAYS = {PROMPT: "prompts", MODEL: "models", RELEASE: "releases"}
# Each trace's set of values on a lane, as one balance level.
_SETS = {
    PROMPT: "arrayStringConcat(arraySort(prompts), ', ')",
    MODEL: "arrayStringConcat(arraySort(models), ', ')",
    RELEASE: "arrayStringConcat(arraySort(releases), ', ')",
}
# The prompt versions and models of a trace's LLM spans, as plain strings. A
# model reads "provider/model", as the model lane names it. Membership never
# depends on which span is the root.
_RAN = """groupUniqArrayIf(toString(assumeNotNull(latest_prompt_version_id)),
                latest_observation_type = 'llm'
                    AND latest_prompt_version_id IS NOT NULL) AS prompts,
            groupUniqArrayIf(
                CAST(if(latest_provider != '',
                    concat(latest_provider, '/', latest_model), latest_model) AS String),
                latest_observation_type = 'llm' AND latest_model != '') AS models,
            groupUniqArrayIf(CAST(latest_release AS String),
                latest_release != '') AS releases"""
# A span's storage key: every version of a span shares it.
_SPAN_KEY = (
    "project_id, observation_type, service_name, toStartOfHour(start_time), "
    "trace_id, id"
)
# A trace's root span, and the order that picks one when there are several:
# the earliest start, then the span id, as the runtime metrics pick it.
_ROOT = "(latest_parent_span_id IS NULL OR latest_parent_span_id = '')"
_ROOT_ORDER = (
    "tuple(latest_start_time, latest_id, latest_observation_type, latest_service_name)"
)


def dimension_column(dimension) -> str:
    return DAY if dimension == DAY else f"{dimension}_set"


def _hourly(time, value) -> str:
    """Sparse UTC hour, total and item count arrays, combined without splitting traces."""
    return (
        f"sumMap([toUnixTimestamp(toStartOfHour({time}, 'UTC'))], "
        f"[toFloat64({value})], [toUInt64(1)])"
    )


def _trace_spans(start, kind) -> str:
    """Per trace, from the newest version of each span when that version is
    live and starts in the window: the versions and models it ran, its
    spans, errored spans and cost, its root span's latency and whether it has
    a root in the window (``rooted``; a trace without one adds no latency),
    its LLM and tool spans, and its output tokens. Tokens follow the trace
    usage rule, so a wrapper span that repeats its LLM spans' usage is not
    counted twice. Spans are pruned to the window's hours before the newest
    version is chosen, so the window and liveness apply to that version. The
    ``release`` column is read only for a candidate of that ``kind``: a span
    stored before the column works it out from its attribute maps, which a
    prompt version or a model does not need."""
    # Most spans need only the map keys. Read values in the disjoint branch
    # that can affect token accounting, before selecting the newest version.
    release = "release" if kind == RELEASE else "'' AS release"
    columns = f"""project_id, observation_type, service_name, start_time, trace_id,
                id, parent_span_id, name, status, prompt_version_id, model, provider,
                cost, total_tokens, prompt_tokens, completion_tokens, latency_ms,
                {release}, is_deleted, _version"""
    hours = f"""project_id = %(project_id)s
              AND toStartOfHour(start_time) >= %({start}_hour)s
              AND toStartOfHour(start_time) < %(end_hour)s"""
    marked = """(has(attrs_string.keys, 'fi.usage.contribution') OR
                (observation_type != 'llm' AND has(attrs_string.keys, 'gen_ai.operation.name')))"""
    spans = f"""
            SELECT {columns}, tuple(0, 0, 0) AS token_flags
            FROM spans PREWHERE {hours} AND NOT {marked}
            UNION ALL
            SELECT {columns}, tuple(attrs_string['fi.usage.contribution'] = 'none',
                0, attrs_string['gen_ai.operation.name'] = 'invoke_agent') AS token_flags
            FROM spans PREWHERE {hours} AND {marked}
            """  # noqa: S608 - fragments built in code; values are bound
    span_hours = _hourly("latest_start_time", "100 * (latest_status = 'ERROR')")
    usage_agg = usage_aggregate_sql(
        prefix="latest_",
        coverage="latest_usage_coverage",
        materialized=True,
    )
    return f"""
        SELECT trace_id, first_day, prompts, models, releases, span_hours,
            errored, span_n, cost_sum, latency_root, rooted, llm_n,
            toFloat64(ifNull(usage_metrics.5, 0)) AS output_tokens_sum,
            tool_n,
            usage_metrics.2 AS usage_cost,
            usage_metrics.3 AS usage_total_tokens,
            usage_metrics.4 AS usage_prompt_tokens,
            usage_metrics.5 AS usage_completion_tokens
        FROM (
            SELECT trace_id, toStartOfDay(min(latest_start_time), 'UTC') AS first_day,
                {_RAN},
                {span_hours} AS span_hours,
                toFloat64(countIf(latest_status = 'ERROR')) AS errored,
                toFloat64(count()) AS span_n, sum(latest_cost) AS cost_sum,
                toFloat64(argMinIf(latest_latency_ms, {_ROOT_ORDER}, {_ROOT}))
                    AS latency_root,
                toFloat64(countIf({_ROOT}) > 0) AS rooted,
                toFloat64(countIf(latest_observation_type = 'llm')) AS llm_n,
                toFloat64(countIf(latest_observation_type = 'tool')) AS tool_n,
                {usage_agg}
            FROM (
                SELECT trace_id, id AS latest_id,
                    observation_type AS latest_observation_type,
                    service_name AS latest_service_name,
                    argMax(tuple(start_time, parent_span_id, name, status,
                        prompt_version_id, model, provider, ifNull(cost, 0),
                        ifNull(total_tokens, 0), ifNull(prompt_tokens, 0),
                        ifNull(completion_tokens, 0), ifNull(latency_ms, 0),
                        is_deleted, token_flags, release), _version) AS latest_span,
                    latest_span.1 AS latest_start_time,
                    latest_span.2 AS latest_parent_span_id,
                    latest_span.3 AS latest_name,
                    latest_span.4 AS latest_status,
                    latest_span.5 AS latest_prompt_version_id,
                    latest_span.6 AS latest_model,
                    latest_span.7 AS latest_provider,
                    latest_span.8 AS latest_cost,
                    latest_span.9 AS latest_total_tokens,
                    latest_span.10 AS latest_prompt_tokens,
                    latest_span.11 AS latest_completion_tokens,
                    latest_span.12 AS latest_latency_ms,
                    latest_span.13 AS latest_is_deleted,
                    latest_span.14 AS latest_usage_coverage,
                    latest_span.15 AS latest_release
                FROM ({spans}) AS versions
                GROUP BY {_SPAN_KEY}
            ) AS latest_spans
            WHERE latest_is_deleted = 0
              AND latest_start_time >= %({start})s AND latest_start_time < %(end)s
            GROUP BY trace_id
        ) AS trace_usage
        ARRAY JOIN trace_usage_metrics AS usage_metrics"""


def _span_traces(kind) -> str:
    """The series counts physical span rows; membership and other measures
    use the latest live spans. A trace with no live spans stays in the whole."""
    return f"""
        SELECT if(ran.span_n > 0, ran.first_day, reported.day) AS day,
            prompts, models, releases, reported.total AS total,
            reported.items AS items,
            span_hours AS observations, errored, span_n, cost_sum, latency_root,
            rooted, llm_n, output_tokens_sum, tool_n, toUInt8(0) AS session_row
        FROM (
            SELECT trace_id, toStartOfDay(min(start_time), 'UTC') AS day,
                toFloat64(countIf(status = 'ERROR')) * 100 AS total,
                toFloat64(count()) AS items
            FROM spans
            WHERE project_id = %(project_id)s
              AND toStartOfHour(start_time) >= %(start_hour)s
              AND toStartOfHour(start_time) < %(end_hour)s
              AND start_time >= %(start)s AND start_time < %(end)s
            GROUP BY trace_id
        ) AS reported
        LEFT JOIN ({_trace_spans("start", kind)}
        ) AS ran ON reported.trace_id = ran.trace_id
        """  # noqa: S608 - fragments built in code; values are bound


def _eval_traces(output, kind) -> str:
    """Eval rows -> trace -> the versions and models of the trace's LLM spans.

    Each row's newest version is kept without ``FINAL``, as the eval series
    reads it: only the rows it counts (``EVAL_COUNTED``), a pass/fail verdict
    as 100 or 0 and a score times 100. A trace with no span in
    range keeps its rows with no versions or models, so they stay in the
    metric's whole but in neither group. Rows with no trace, as a session
    eval writes, come as one row of their own (``session_row`` 1), so the
    comparison can count them and leave them out of both groups and the
    whole; every other row has ``session_row`` 0.
    """
    table, live = eval_logger_source(include_cdc_tombstone_guard=True)
    version = eval_logger_version_column(table)
    item, counted = EVAL_ROW_VALUES[output], EVAL_COUNTED[output]
    return f"""
        SELECT scored.day AS day, ran.prompts AS prompts, ran.models AS models,
            ran.releases AS releases, scored.total AS total, scored.items AS items,
            scored.eval_hours AS observations,
            ran.errored AS errored, ran.span_n AS span_n, ran.cost_sum AS cost_sum,
            ran.latency_root AS latency_root, ran.rooted AS rooted,
            ran.llm_n AS llm_n, ran.output_tokens_sum AS output_tokens_sum,
            ran.tool_n AS tool_n, scored.session_row AS session_row
        FROM (
            SELECT if(isNull(trace_id), '',
                    toString(assumeNotNull(trace_id))) AS trace,
                isNull(trace_id) AS session_row,
                toStartOfDay(min(created_at), 'UTC') AS day,
                {_hourly("created_at", "item")} AS eval_hours,
                sum(item) AS total, toFloat64(count()) AS items
            FROM (
                SELECT id, trace_id, created_at, {item} AS item,
                    ({live}) AS row_live,
                    ({eval_completed_predicate(table)}) AS row_completed,
                    ({counted}) AS row_counted
                FROM {table}
                PREWHERE custom_eval_config_id = toUUID(%(config_id)s)
                  AND created_at >= %(start)s AND created_at < %(end)s
                ORDER BY {version} DESC
                LIMIT 1 BY id
            )
            WHERE row_live AND row_counted
            GROUP BY trace, session_row
        ) AS scored
        LEFT JOIN ({_trace_spans("trace_start", kind)}
        ) AS ran ON scored.trace = ran.trace_id"""


def _hour(value):
    return value.replace(minute=0, second=0, microsecond=0)


def _ran(kind, key, values, start, end) -> tuple[str, dict]:
    """Whether a trace ran one of ``values``, and the params, named by ``key``:
    a model by its name with or without the provider, as the model lane counts
    both as one model unless two providers serve it."""
    if kind == MODEL:
        return ran_models(key, values, start, end)
    ran = f"hasAny({_ARRAYS[kind]}, CAST(%({key})s, 'Array(String)'))"
    return ran, {key: list(values)}


def _traces(project_id, metric, start, end, candidate) -> tuple[str, str, str, dict]:
    """The per-trace statement, the membership predicate, the predicate of a
    trace that ran the candidate, and the params.

    A trace is compared when it ran the candidate or, for a prompt, another
    version of the candidate's template (``peers``); for a model, any model;
    for a release, any release. A trace that ran a model or a release first
    seen after the candidate (``later``), and not the candidate, is not.
    """
    params = bounded_params(project_id, start, end)
    kind = candidate["kind"]
    params["value"] = candidate["value"]
    if kind != RELEASE:
        params["read_bytes"] = COMPARE_READ_BYTES
    had = f"has({_ARRAYS[kind]}, %(value)s)"
    if kind == MODEL:
        had, names = ran_models("spellings", [candidate["value"]], start, end)
        params.update(names)
    if metric["type"] == "eval_metric":
        traces = _eval_traces(metric["output"], candidate["kind"])
        params["config_id"] = metric["id"]
        params["trace_start"] = naive_utc(start - TRACE_LOOKBACK)
        span_start = "trace_start"
    else:
        traces = _span_traces(candidate["kind"])
        span_start = "start"
    # The hours the spans are pruned to; a span's versions share its hour.
    params[f"{span_start}_hour"] = _hour(params[span_start])
    end_hour = _hour(params["end"])
    if end_hour < params["end"]:
        end_hour += timedelta(hours=1)
    params["end_hour"] = end_hour
    if kind == PROMPT:
        params["peers"] = list(candidate.get("peers", ()))
        member = (
            "(has(prompts, %(value)s)"
            " OR hasAny(prompts, CAST(%(peers)s, 'Array(String)')))"
        )
    else:
        member = f"notEmpty({_ARRAYS[kind]})"
        if candidate.get("later"):
            later, names = _ran(kind, "later", candidate["later"], start, end)
            params.update(names)
            member = f"({member} AND ({had} OR NOT {later}))"
    return traces, member, had, params


def compare_query(project_id, metric, start, end, candidate, dims) -> tuple[str, dict]:
    """One row per balance cell. Each selected own-lane set contributes its
    shared-day counts to one existing cell per side, not another result row.

    ``item_hours`` holds the cell's items by UTC hour, so a caller can count
    them over any part of the window, and ``own_hours`` those of the traces
    that tell the candidate's own lane ran: for a model that names the one it
    took the place of (``replaces``), a trace on either or on one that came
    after them (``successors``), as any other model may be another agent's;
    else one of either group or on a ``later`` one."""
    traces, member, had, params = _traces(project_id, metric, start, end, candidate)
    kind = candidate["kind"]
    own = "member"
    if kind == MODEL and candidate.get("replaces"):
        lane = [
            candidate["value"],
            candidate["replaces"],
            *candidate.get("successors", ()),
        ]
        own, names = ran_models("own_models", lane, start, end)
        params.update(names)
    elif candidate.get("later"):
        later, names = _ran(kind, "later", candidate["later"], start, end)
        params.update(names)
        own = f"(member OR {later})"
    sets = [dim for dim in dims if dim != DAY]
    columns = "".join(
        f"if(member, {_SETS[dim]}, '') AS {dimension_column(dim)}, " for dim in sets
    )
    keys = "".join(f", {dimension_column(dim)}" for dim in sets)
    params["side_levels"] = MAX_SIDE_LEVELS
    sql = f"""
    WITH labelled AS (
        SELECT *, {member} AS member, {had} AS had,
            {own} AS own, {_SETS[kind]} AS own_level
        FROM ({traces}) AS per_trace
    ), dated AS (
        SELECT *, uniqExactIf(had, member AND NOT session_row AND items > 0)
            OVER (PARTITION BY day) = 2 AS shared_day
        FROM labelled
    ), counted AS (
        SELECT *, countIf(shared_day AND member AND had) OVER levels AS with_n,
            countIf(shared_day AND member AND NOT had) OVER levels AS without_n,
            row_number() OVER (PARTITION BY member, had, own_level
                ORDER BY shared_day DESC) AS representative
        FROM dated WINDOW levels AS (PARTITION BY own_level)
    ), ranked AS (
        SELECT *, dense_rank() OVER (PARTITION BY member, had
            ORDER BY if(had, with_n, without_n) DESC, own_level) AS side_rank
        FROM counted
    )
    SELECT day, member, had, session_row, {columns}
        sumMapIf(observations.1, observations.2, observations.3,
            shared_day AND member AND NOT had AND NOT session_row) AS control_hours,
        sumMap(observations.1, observations.3) AS item_hours,
        sumMapIf(observations.1, observations.3, own) AS own_hours,
        groupArrayIf(tuple(own_level, with_n, without_n), shared_day AND member
            AND representative = 1 AND side_rank <= %(side_levels)s) AS side_levels,
        count() AS traces, sum(items) AS m_sum, sum(total) AS y_sum,
        sum(items * items) AS m_sq, sum(total * total) AS y_sq,
        sum(total * items) AS ym_sum, sum(errored) AS e_sum,
        sum(span_n) AS s_sum, sum(cost_sum) AS c_sum,
        sum(latency_root) AS l_sum, sum(rooted) AS r_sum, sum(llm_n) AS g_sum,
        sum(output_tokens_sum) AS o_sum, sum(tool_n) AS t_sum
    FROM ranked
    GROUP BY day, member, had, session_row{keys}
    ORDER BY day{STATEMENT_BOUNDS}"""
    return sql, params
