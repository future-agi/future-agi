"""Read-only per-version behaviour for change explanations: what the traces
that ran a prompt version or model do, against the traces that ran another
version of its template or another model.

The prompt versions and models a trace ran are the ``groupUniqArray`` of its
LLM spans, never its root span's. Only spans linked to a version
(``prompt_version_id``) count: a span that names its template and version only
in its attributes adds no version to its trace. Every span of the project in
the window is read once, by its newest stored copy, so a trace's tool calls,
spans and errors count whatever their type; the version arrays, LLM calls and
output tokens come from its LLM spans only. A span is found in the whole UTC
hours the window touches and kept when its newest copy is in the window and
live, so a copy moved across the window's edge still replaces the one before.
The measures and path reads take no span text, and return rows per UTC day and
side, or per side and path with each step's median ``latency_ms``. The pairs
read returns at most ``MAX_PAIRS`` pairs of trace ids and whether each run
failed, and the transcript read the first LLM and tool spans of the two traces
it is given, their text cut to ``MAX_TEXT_CHARS``, with the session each span
records. The arrival read returns, for each of those traces, when the first
stored copy of any of its spans arrived; it alone reads every stored copy, not
only the newest. Each statement carries its own byte, result row and result
byte caps, and the candidate, its peers, the days, the trace ids and every
bound are parameters.
"""

from datetime import UTC, datetime, timedelta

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
    ran_models,
)
from tracer.services.clickhouse.v2.query_builders.why_series import EVAL_COUNTED

PROMPT = "prompt"
MODEL = "model"
KINDS = (PROMPT, MODEL)
# A path is the names of the root span's direct children and the tool spans
# under them, in start order, up to this many. One more is read so a run with
# more steps is marked truncated.
MAX_STEPS = 8
# The measures read returns a map of tool span names per day and side, which
# the shared row cap does not bound; this caps the bytes of each result.
MAX_RESULT_BYTES = 16 * 1024**2
# Matched pairs read, in the order of the hash of the candidate run's trace id.
MAX_PAIRS = 200
# LLM and tool spans read per trace for a transcript, and the characters of
# each span's input and output.
MAX_TRANSCRIPT_SPANS = 12
MAX_TEXT_CHARS = 16_000
HOUR = timedelta(hours=1)

_BOUNDS = f"""{STATEMENT_BOUNDS},
        max_result_bytes = %(result_bytes)s"""
_ARRAYS = {PROMPT: "prompts", MODEL: "models"}
# The project's spans in the whole UTC hours the window touches
# (``scan_start``, ``scan_end``), where each span's copies are compared.
_SCAN = """project_id = %(project_id)s
              AND start_time >= %(scan_start)s AND start_time < %(scan_end)s"""
_WINDOW = "start_time >= %(start)s AND start_time < %(end)s"


def _newest(extra: str = "") -> str:
    """Each span of the project in the window once: its newest stored copy by
    ``_version``, without FINAL, kept when that copy is in the window. The
    caller keeps it only when that newest copy is live, so an updated span
    counts once and a deleted one never comes back, even when its newest copy
    moved across the window's edge. ``extra`` adds columns a read needs beyond
    the shared ones."""
    return f"""(
            SELECT * FROM (
                SELECT trace_id, id, parent_span_id, start_time, name,
                    observation_type, service_name, prompt_version_id, provider,
                    model, completion_tokens, status, is_deleted{extra}
                FROM spans
                WHERE {_SCAN}
                ORDER BY _version DESC
                LIMIT 1 BY trace_id, id
            )
            WHERE {_WINDOW}
        )"""  # noqa: S608 - fragments built in code; values are bound


_NEWEST = _newest()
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
# children, with the tool spans under them, make the trace's path.
_ROOTS = f"""
                    SELECT trace_id, argMin(id, start_time)
                    FROM {_NEWEST}
                    WHERE is_deleted = 0 AND parent_span_id = ''
                    GROUP BY trace_id
                """  # noqa: S608 - fragments built in code; values are bound
# A run's cell: the service and name of its earliest root span and the name
# of its earliest tool span (empty with none); whether it has a root span in
# the window; and whether a span of it errored, as ``_MEASURES`` counts it.
_CELL = """argMinIf(service_name, (start_time, id), parent_span_id = '')
                AS service,
            argMinIf(name, (start_time, id), parent_span_id = '') AS entry,
            argMinIf(name, (start_time, id), observation_type = 'tool')
                AS tool,
            countIf(parent_span_id = '') > 0 AS rooted,
            toUInt8(countIf(status = 'ERROR') > 0) AS errored"""


def _params(project_id, start, end) -> dict:
    """The bounds of a read: the window, the whole UTC hours it touches
    (``scan_start``, ``scan_end``) and the caps."""
    params = bounded_params(project_id, start, end)
    params["result_bytes"] = MAX_RESULT_BYTES
    params["scan_start"] = params["start"].replace(minute=0, second=0, microsecond=0)
    last = params["end"].replace(minute=0, second=0, microsecond=0)
    params["scan_end"] = last if last == params["end"] else last + HOUR
    return params


def _membership(project_id, start, end, candidate) -> tuple[str, str, dict]:
    """The predicate of a compared trace, the predicate of side b and the
    params.

    Side b ran the candidate; a trace that also ran another version or model
    counts there. Side a ran, for a prompt, another version of the candidate's
    template (``peers``) and, for a model, any other model.
    """
    params = _params(project_id, start, end)
    params["value"] = candidate["value"]
    params["peers"] = list(candidate.get("peers", ()))
    had = f"has({_ARRAYS[candidate['kind']]}, %(value)s)"
    if candidate["kind"] == MODEL:
        had, names = ran_models("spellings", [candidate["value"]], start, end)
        params.update(names)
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
    ORDER BY day, had{_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def path_query(project_id, start, end, candidate, days) -> tuple[str, dict]:
    """Each side's most common path on ``days`` (UTC dates, YYYY-MM-DD), its
    traces and whether it is ``truncated``. A path is the names of the
    trace's root span's direct children and of every tool span under them,
    however deep (a tool an LLM call ran), in start order, its first
    ``MAX_STEPS``: the steps a run took, tool calls included. It is truncated
    when the run has more steps, and runs group by path and that flag, so a
    run of exactly ``MAX_STEPS`` steps never pools with a longer one. A trace
    whose root started before the window, or with no step under its root,
    has none.

    ``step_ms`` is each step's median ``latency_ms`` over the path's runs, in
    step order (the upper middle value of an even count; 0 where the spans
    recorded no time)."""
    member, had, params = _membership(project_id, start, end, candidate)
    params["days"] = list(days)
    newest = _newest(", latency_ms")
    sql = f"""
    SELECT {had} AS had, arraySlice(steps, 1, {MAX_STEPS}) AS path,
        length(steps) > {MAX_STEPS} AS truncated, count() AS traces,
        quantileExactForEach(0.5)(arraySlice(durations, 1, {MAX_STEPS}))
            AS step_ms
    FROM (
        SELECT toStartOfDay(min(start_time), 'UTC') AS day, {_RAN},
            groupArraySortedIf({MAX_STEPS + 1})(
                (start_time, name, latency_ms),
                (trace_id, parent_span_id) IN ({_ROOTS}
                )
                OR (observation_type = 'tool' AND parent_span_id != '')
            ) AS children,
            arrayMap(step -> step.2, children) AS steps,
            arrayMap(step -> step.3, children) AS durations,
            countIf(parent_span_id = '') > 0 AS rooted
        FROM {newest}
        WHERE is_deleted = 0
        GROUP BY trace_id
    )
    WHERE {member} AND rooted AND notEmpty(steps)
      AND has(CAST(%(days)s, 'Array(String)'), toString(toDate(day)))
    GROUP BY had, path, truncated
    ORDER BY traces DESC, path, truncated
    LIMIT 1 BY had{_BOUNDS}"""  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def pairs_query(
    project_id, start, end, candidate, days, eval_config_id=None, as_of=None
) -> tuple[str, dict]:
    """Matched pairs on ``days`` (UTC dates, YYYY-MM-DD): per pair its UTC
    ``day``, the trace id and ``failed`` flag of the run without the
    candidate (``a_trace``, ``a_failed``) and of the run with it
    (``b_trace``, ``b_failed``), and ``pair_hash``, the hash of ``b_trace``.

    Runs pair within one UTC day and one cell (``_CELL``): in each day, cell
    and side the runs are ranked by ``cityHash64(trace_id)``, then trace id,
    and the runs of the same rank on the two sides make a pair. A run with no
    root span in the window has no cell and is not paired. The first
    ``MAX_PAIRS`` pairs by ``pair_hash``, then ``b_trace``, are returned.

    A run failed when a span of it errored or, with ``eval_config_id`` (a
    pass/fail eval the caller has checked belongs to the project), when that
    eval failed it: each target the eval scored on the trace (the trace, or
    one of its spans) counts by its newest live, completed score, by creation
    time and then log id, and the run failed when one of them failed. A run
    the eval did not score is not paired. Scores are read from the window's
    start up to ``as_of`` (now when not given), so a run scored long after it
    ran keeps its score, and only for the traces with a live span in the
    window.
    """
    member, had, params = _membership(project_id, start, end, candidate)
    params["days"] = list(days)
    params["pairs"] = MAX_PAIRS
    failed, scored = "errored", ""
    if eval_config_id is not None:
        table, live = eval_logger_source(include_cdc_tombstone_guard=True)
        completed = eval_completed_predicate(table)
        version = eval_logger_version_column(table)
        params["config_id"] = str(eval_config_id)
        params["as_of"] = naive_utc(as_of or datetime.now(UTC))
        failed = "scores.failed"
        # Each log row of the window's live traces by its newest stored copy,
        # then each scored target by its newest live, completed log row. The
        # trace ids keep the read, in every month up to ``as_of``, to the
        # granules that hold them: by the legacy table's sort key, which
        # leads with the trace id, or the v2 table's trace index.
        scored = f"""
                INNER JOIN (
                    SELECT scored_trace, toUInt8(min(passed) = 0) AS failed
                    FROM (
                        SELECT toString(assumeNotNull(trace_id)) AS scored_trace,
                            ifNull(observation_span_id, '') AS target,
                            assumeNotNull(output_bool) AS passed, created_at,
                            toString(id) AS log_id
                        FROM (
                            SELECT id, trace_id, observation_span_id, created_at,
                                output_bool, ({live}) AS row_live,
                                ({completed}) AS row_completed
                            FROM {table}
                            PREWHERE custom_eval_config_id = toUUID(%(config_id)s)
                              AND created_at >= %(start)s
                              AND created_at <= %(as_of)s
                              AND trace_id IN (
                                  SELECT toUUIDOrZero(trace_id)
                                  FROM {_NEWEST}
                                  WHERE is_deleted = 0
                              )
                            ORDER BY {version} DESC
                            LIMIT 1 BY id
                        )
                        WHERE row_live AND {EVAL_COUNTED[PASS_FAIL]}
                          AND trace_id IS NOT NULL
                        ORDER BY created_at DESC, log_id DESC
                        LIMIT 1 BY scored_trace, target
                    )
                    GROUP BY scored_trace
                ) AS scores ON runs.trace_id = scores.scored_trace
                """  # noqa: S608 - fragments built in code; values are bound
    sql = f"""
    SELECT day, a_trace, a_failed, b_trace, b_failed,
        cityHash64(b_trace) AS pair_hash
    FROM (
        SELECT day, service, entry, tool, slot,
            anyIf(trace_id, had = 0) AS a_trace,
            anyIf(failed, had = 0) AS a_failed,
            anyIf(trace_id, had = 1) AS b_trace,
            anyIf(failed, had = 1) AS b_failed
        FROM (
            SELECT trace_id, had, day, service, entry, tool, failed,
                row_number() OVER (
                    PARTITION BY day, service, entry, tool, had
                    ORDER BY cityHash64(trace_id), trace_id
                ) AS slot
            FROM (
                SELECT trace_id, {had} AS had, day, service, entry, tool,
                    {failed} AS failed
                FROM (
                    SELECT trace_id,
                        toStartOfDay(min(start_time), 'UTC') AS day, {_RAN},
                        {_CELL}
                    FROM {_NEWEST}
                    WHERE is_deleted = 0
                    GROUP BY trace_id
                ) AS runs{scored}
                WHERE {member} AND rooted
                  AND has(CAST(%(days)s, 'Array(String)'), toString(toDate(day)))
            )
        )
        GROUP BY day, service, entry, tool, slot
        HAVING count() = 2
    )
    ORDER BY pair_hash, b_trace
    LIMIT %(pairs)s{_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def transcript_query(
    project_id, start, end, trace_ids, *, refs: bool = False
) -> tuple[str, dict]:
    """The first ``MAX_TRANSCRIPT_SPANS`` live LLM and tool spans of each of
    ``trace_ids`` in the window, in start order: per span its ``trace_id``,
    ``observation_type``, the session it records (``trace_session_id``, or
    NULL) and the first ``MAX_TEXT_CHARS`` characters of its input
    (``input_text``) and output (``output_text``). Each span is read by its
    newest stored copy, as in the other reads, and kept when that copy is in
    the window and live.

    With ``refs`` (the trajectory read state projects the pointer columns),
    each text is a content ref (``trajectory_refs.content_ref_sql``) around
    that same cut, with the span's pointers: on a deduplicated span the
    stored text is only a preview, and the caller rebuilds the cut from the
    span's items (``pairs``). Without, the statement names no pointer column,
    exactly as before the store existed."""
    params = _params(project_id, start, end)
    params["trace_ids"] = tuple(str(trace) for trace in trace_ids)
    params["chars"] = MAX_TEXT_CHARS
    params["spans"] = MAX_TRANSCRIPT_SPANS
    input_text = "substringUTF8(input, 1, %(chars)s)"
    output_text = "substringUTF8(output, 1, %(chars)s)"
    pointers = ""
    if refs:
        from tracer.services.clickhouse.v2.trajectory_refs import content_ref_sql

        input_text = content_ref_sql("input", text_sql=input_text)
        output_text = content_ref_sql("output", text_sql=output_text)
        pointers = (
            ",\n            project_id, payload_encoding, payload_envelope,"
            " item_scope_id, input_item_hashes, output_item_hashes,"
            " tool_def_hashes, created_at"
        )
    # PREWHERE keeps the input and output columns, the widest of a span, to
    # the granules that hold the two traces.
    sql = f"""
    SELECT trace_id, observation_type, trace_session_id,
        {input_text} AS input_text,
        {output_text} AS output_text
    FROM (
        SELECT trace_id, id, start_time, observation_type, trace_session_id,
            input, output, is_deleted{pointers}
        FROM spans
        PREWHERE {_SCAN}
          AND trace_id IN %(trace_ids)s
        ORDER BY _version DESC
        LIMIT 1 BY trace_id, id
    )
    WHERE is_deleted = 0 AND observation_type IN ('llm', 'tool')
      AND {_WINDOW}
    ORDER BY trace_id, start_time, id
    LIMIT %(spans)s BY trace_id{_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def units_present_query(
    project_id, start, end, unit_ids, *, sessions: bool
) -> tuple[str, dict]:
    """Which of ``unit_ids`` (session ids with ``sessions``, else trace ids)
    have a live stored span copy in the whole UTC hours the window touches:
    one ``unit`` row each, the id as text. It reads ids only, never span
    text, so a topic's example pair can pick the sessions whose spans are
    still there before it reads any transcript."""
    params = _params(project_id, start, end)
    params["unit_ids"] = tuple(str(unit) for unit in unit_ids)
    column = "trace_session_id" if sessions else "trace_id"
    # Compared as text, so an id that is not a UUID never fails the read of
    # a UUID column; it matches nothing there.
    sql = f"""
    SELECT DISTINCT toString({column}) AS unit
    FROM spans
    PREWHERE {_SCAN}
      AND toString({column}) IN %(unit_ids)s
    WHERE is_deleted = 0
    ORDER BY unit{_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def arrival_query(project_id, start, end, trace_ids) -> tuple[str, dict]:
    """When each of ``trace_ids`` first arrived: per trace with a span in the
    whole UTC hours the window touches, its ``trace_id`` and the earliest
    ``created_at`` of any stored copy of its spans (``arrived``). Every copy
    counts, not only each span's newest, so a span updated since keeps when
    its first copy arrived, and a copy in an hour the window only partly
    covers counts too; a copy that marks a span deleted does not. A trace
    with no span there has no row."""
    params = _params(project_id, start, end)
    params["trace_ids"] = tuple(str(trace) for trace in trace_ids)
    sql = f"""
    SELECT trace_id, min(created_at) AS arrived
    FROM spans
    WHERE {_SCAN}
      AND trace_id IN %(trace_ids)s AND is_deleted = 0
    GROUP BY trace_id
    ORDER BY trace_id{_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params
