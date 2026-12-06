"""Read-only per-version behaviour for change explanations: what the traces
that ran a prompt version or model do, against the traces that ran another
version of its template or another model.

The prompt versions and models a trace ran are the ``groupUniqArray`` of its
LLM spans, never its root span's. Only spans linked to a version
(``prompt_version_id``) count: a span that names its template and version only
in its attributes adds no version to its trace. Every span of the project in
the window is read once, by its newest stored copy, so a trace's tool calls,
spans and errors count whatever their type; the version arrays, LLM calls and
output tokens come from its LLM spans only. Nothing per trace leaves
ClickHouse: rows come per UTC day and side, or per side and path. Each
statement carries its own byte, result row and result byte caps, and the
candidate, its peers, the days and every bound are parameters.
"""

from tracer.services.clickhouse.v2.query_builders.why_events import (
    STATEMENT_BOUNDS,
    bounded_params,
)

PROMPT = "prompt"
MODEL = "model"
KINDS = (PROMPT, MODEL)
# A path is the names of the root span's direct children in start order, up to
# this many. One more is read so a run with more children is marked truncated.
MAX_STEPS = 8
# The measures read returns a map of tool span names per day and side, which
# the shared row cap does not bound; this caps the bytes of each result.
MAX_RESULT_BYTES = 16 * 1024**2

_BOUNDS = f"""{STATEMENT_BOUNDS},
        max_result_bytes = %(result_bytes)s"""
_ARRAYS = {PROMPT: "prompts", MODEL: "models"}
_SPANS = """project_id = %(project_id)s
              AND start_time >= %(start)s AND start_time < %(end)s"""
# Each span of the project in the window once: its newest stored copy by
# ``_version``, without FINAL. The caller keeps it only when that newest copy
# is live, so an updated span counts once and a deleted one never comes back.
_NEWEST = f"""(
            SELECT trace_id, id, parent_span_id, start_time, name,
                observation_type, prompt_version_id, provider, model,
                completion_tokens, status, is_deleted
            FROM spans
            WHERE {_SPANS}
            ORDER BY _version DESC
            LIMIT 1 BY trace_id, id
        )"""
# The prompt versions and models of a trace's LLM spans, as plain strings. A
# model reads "provider/model", as the model lane names it.
_RAN = """groupUniqArrayIf(toString(assumeNotNull(prompt_version_id)),
                observation_type = 'llm' AND prompt_version_id IS NOT NULL)
                AS prompts,
            groupUniqArrayIf(
                CAST(if(provider != '', concat(provider, '/', model), model)
                    AS String),
                observation_type = 'llm' AND model != '') AS models"""
# Each trace's measures, as Float64 so sums of squares cannot overflow, and its
# tool spans counted per span name.
_MEASURES = """toFloat64(countIf(observation_type = 'llm')) AS llm_calls,
            toFloat64(count()) AS span_n,
            toFloat64(sumIf(completion_tokens, observation_type = 'llm'))
                AS output_tokens,
            toFloat64(countIf(status = 'ERROR') > 0) AS errored,
            sumMapIf([name], [toUInt64(1)], observation_type = 'tool') AS tools"""
# The earliest live span of each trace with no parent: the root whose direct
# children make the trace's path.
_ROOTS = f"""
                    SELECT trace_id, argMin(id, start_time)
                    FROM {_NEWEST}
                    WHERE is_deleted = 0 AND parent_span_id = ''
                    GROUP BY trace_id"""


def _membership(project_id, start, end, candidate) -> tuple[str, str, dict]:
    """The predicate of a compared trace, the predicate of side b and the
    params.

    Side b ran the candidate; a trace that also ran another version or model
    counts there. Side a ran, for a prompt, another version of the candidate's
    template (``peers``) and, for a model, any other model.
    """
    params = bounded_params(project_id, start, end)
    params["result_bytes"] = MAX_RESULT_BYTES
    params["value"] = candidate["value"]
    params["peers"] = list(candidate.get("peers", ()))
    had = f"has({_ARRAYS[candidate['kind']]}, %(value)s)"
    if candidate["kind"] == PROMPT:
        member = (
            "(has(prompts, %(value)s)"
            " OR hasAny(prompts, CAST(%(peers)s, 'Array(String)')))"
        )
    else:
        member = "notEmpty(models)"
    return member, had, params


def measures_query(project_id, start, end, candidate) -> tuple[str, dict]:
    """Per UTC day and side (``had``) of the compared traces: the traces, and
    the sums, sums of squares and the tokens by LLM calls cross product each
    per-run mean and its spread need; the errored traces; and per tool span
    name, the calls and the sum of each trace's calls squared."""
    member, had, params = _membership(project_id, start, end, candidate)
    sql = f"""
    SELECT day, {had} AS had, count() AS traces,
        sum(llm_calls) AS llm_sum, sum(llm_calls * llm_calls) AS llm_sq,
        sum(span_n) AS span_sum, sum(span_n * span_n) AS span_sq,
        sum(output_tokens) AS token_sum,
        sum(output_tokens * output_tokens) AS token_sq,
        sum(output_tokens * llm_calls) AS token_llm,
        sum(errored) AS errored_sum,
        sumMap(tools.1, tools.2) AS tool_sum,
        sumMap(tools.1, arrayMap(calls -> calls * calls, tools.2)) AS tool_sq
    FROM (
        SELECT toStartOfDay(min(start_time), 'UTC') AS day, {_RAN},
            {_MEASURES}
        FROM {_NEWEST}
        WHERE is_deleted = 0
        GROUP BY trace_id
    )
    WHERE {member}
    GROUP BY day, had
    ORDER BY day, had{_BOUNDS}"""
    return sql, params


def path_query(project_id, start, end, candidate, days) -> tuple[str, dict]:
    """Each side's most common path on ``days`` (UTC dates, YYYY-MM-DD), its
    traces and whether it is ``truncated``. A path is the names of the
    trace's root span's direct children in start order, its first
    ``MAX_STEPS``; it is truncated when the root has more children, and runs
    group by path and that flag, so a run of exactly ``MAX_STEPS`` steps never
    pools with a longer one. A trace whose root started before the window, or
    whose root has no child, has none."""
    member, had, params = _membership(project_id, start, end, candidate)
    params["days"] = list(days)
    sql = f"""
    SELECT {had} AS had, arraySlice(steps, 1, {MAX_STEPS}) AS path,
        length(steps) > {MAX_STEPS} AS truncated, count() AS traces
    FROM (
        SELECT toStartOfDay(min(start_time), 'UTC') AS day, {_RAN},
            arrayMap(step -> step.2, groupArraySortedIf({MAX_STEPS + 1})(
                (start_time, name),
                (trace_id, parent_span_id) IN ({_ROOTS}
                ))) AS steps
        FROM {_NEWEST}
        WHERE is_deleted = 0
        GROUP BY trace_id
    )
    WHERE {member} AND notEmpty(steps)
      AND has(CAST(%(days)s, 'Array(String)'), toString(toDate(day)))
    GROUP BY had, path, truncated
    ORDER BY traces DESC, path, truncated
    LIMIT 1 BY had{_BOUNDS}"""
    return sql, params
