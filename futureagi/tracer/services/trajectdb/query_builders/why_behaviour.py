"""Read-only per-version behaviour for change explanations: what the traces
that ran a prompt version or model do, against the traces that ran another
version of its template or another model.

The prompt versions and models a trace ran are those of its LLM spans, never
its root span's. Only spans linked to a version (``prompt_version``) count: a
span that names its template and version only in its attributes adds no
version to its trace. A trace's tool calls, spans and errors count whatever
their type; the version arrays, LLM calls and output tokens come from its LLM
spans only. Every read is bounded by project and window, over live spans.

The measures and path reads take no span text. TrajectDB has neither
``sumMap`` nor ``quantileExactForEach``, so the measures read returns one row
per day and side and one per tool of it, the path read one row per step, and
``measures_rows`` and ``path_rows`` put them back into one row per day and
side, and per side. The pairs read returns at most ``MAX_PAIRS`` pairs of
trace ids and whether each run failed, and the transcript read the first LLM
and tool spans of the two traces it is given, their text cut to
``MAX_TEXT_CHARS``, with the session each span records.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from tracer.services.trajectdb.query_builders.why_events import (
    DAY_NS,
    EVAL_COUNTED,
    IS_LLM,
    IS_TOOL,
    PASS_FAIL,
    SPAN_SCOPE,
    STATEMENT_BOUNDS,
    Params,
    Row,
    Statement,
    any_of_sql,
    bounded_params,
    bucket_sql,
    eval_rows_sql,
    eval_window_sql,
    ran_models,
    ran_sql,
    timed_rows,
    to_ns,
    touched_hours,
)

PROMPT = "prompt"
MODEL = "model"
KINDS = (PROMPT, MODEL)
# A path is the names of the root span's direct children and the tool spans
# under them, in start order, up to this many. One more is read so a run with
# more steps is marked truncated.
MAX_STEPS = 8
# Matched pairs read, in the order of the hash of the candidate run's trace id.
MAX_PAIRS = 200
# LLM and tool spans read per trace for a transcript, and the characters of
# each span's input and output.
MAX_TRANSCRIPT_SPANS = 12
MAX_TEXT_CHARS = 16_000

# Each trace's measures, as Float64 so sums of squares cannot overflow. The
# inner read is plain counts and sums, which the server takes from its columns.
_MEASURES = f"""
            SELECT trace_id, {bucket_sql(DAY_NS, "first_ns")} AS day,
                toFloat64(llm_rows) AS llm_calls, toFloat64(span_rows) AS span_n,
                toFloat64(token_rows) AS out_tokens,
                if(error_rows > 0, 1.0, 0.0) AS errored
            FROM (
                SELECT trace_id, min(start_ns) AS first_ns, count() AS span_rows,
                    countIf({IS_LLM}) AS llm_rows,
                    sumIf(output_tokens, {IS_LLM}) AS token_rows,
                    countIf(status = 'ERROR') AS error_rows
                FROM spans
                WHERE {SPAN_SCOPE}
                GROUP BY trace_id
            ) AS counted"""  # noqa: S608 - fragments built in code; values are bound
# The window's spans, narrow: reading a parent id takes every span whole, so a
# statement does it once and works on the result.
_LIVE = f"""live AS (
        SELECT trace_id, span_id, start_ns, ifNull(parent_span_id, '') AS parent,
            ifNull(name, '') AS span_name, ifNull(service_name, '') AS service,
            duration_ms, if({IS_TOOL}, 1, 0) AS is_tool,
            if(status = 'ERROR', 1, 0) AS is_error
        FROM spans
        WHERE {SPAN_SCOPE}
    )"""  # noqa: S608 - fragments built in code; values are bound
_FIRST = "tuple(start_ns, span_id)"
# A run's cell: the service and name of its earliest root span and the name
# of its earliest tool span (empty with none); whether it has a root span in
# the window, and that span; and whether a span of it errored, as
# ``_MEASURES`` counts it.
_CELL = f"""
            SELECT trace_id, {bucket_sql(DAY_NS, "min(start_ns)")} AS day,
                ifNull(argMinIf(service, {_FIRST}, parent = ''), '') AS root_service,
                ifNull(argMinIf(span_name, {_FIRST}, parent = ''), '') AS entry,
                ifNull(argMinIf(span_name, {_FIRST}, is_tool = 1), '') AS tool,
                ifNull(argMinIf(span_id, {_FIRST}, parent = ''), '') AS root_id,
                countIf(parent = '') AS roots, max(is_error) AS errored
            FROM live
            GROUP BY trace_id"""  # noqa: S608 - fragments built in code; values are bound
# The sums a side of a day has, in the order the statement returns them.
_SUMS = (
    ("llm_sum", "sum(llm_calls)"),
    ("llm_sq", "sum(llm_calls * llm_calls)"),
    ("span_sum", "sum(span_n)"),
    ("span_sq", "sum(span_n * span_n)"),
    ("token_sum", "sum(out_tokens)"),
    ("token_sq", "sum(out_tokens * out_tokens)"),
    ("token_llm", "sum(out_tokens * llm_calls)"),
    ("errored_sum", "sum(errored)"),
)
_DAYS = "formatDateTime(fromUnixTimestamp64Nano(day), '%Y-%m-%d')"


def _membership(project_id, start, end, candidate) -> tuple[str, str, Params]:
    """The predicate of a compared trace, the predicate of side b and the
    params.

    Side b ran the candidate; a trace that also ran another version or model
    counts there. Side a ran, for a prompt, another version of the candidate's
    template (``peers``) and, for a model, any other model.
    """
    params = bounded_params(project_id, start, end)
    if candidate["kind"] == MODEL:
        had, names = ran_models("spellings", [candidate["value"]], start, end)
        params.update(names)
        return "notEmpty(models)", had, params
    params["value"] = str(candidate["value"])
    params["peers"] = [str(peer) for peer in candidate.get("peers", ())]
    had = "indexOf(prompts, {value:String}) > 0"
    return f"({had} OR {any_of_sql('prompts', 'peers')})", had, params


def _runs_sql(member: str, had: str, traces: str, *columns: str) -> str:
    """The compared traces of ``traces`` with their ``day``, ``columns`` and
    side. A trace with no LLM span ran nothing and is compared with nothing."""
    kept = ", ".join(columns)
    placed = ", ".join(f"placed.{column} AS {column}" for column in columns)
    return f"""
        SELECT trace_id, day, {kept}, {had} AS had FROM (
            SELECT placed.trace_id AS trace_id, placed.day AS day, {placed},
                ran.prompts AS prompts, ran.models AS models
            FROM ({traces}
            ) AS placed
            INNER JOIN {ran_sql()} AS ran ON ran.ran_trace = placed.trace_id
        ) AS joined
        WHERE {member}"""  # noqa: S608 - fragments built in code; values are bound


# -- measures -------------------------------------------------------------------


def measures_query(project_id, start, end, candidate) -> Statement:
    """Per UTC day and side (``had``) of the compared traces: the traces, and
    the sums, sums of squares and the tokens by LLM calls cross product each
    per-run mean and its spread need; the errored traces; and, as rows of their
    own (``part`` 'tool'), per tool span name, the calls and the sum of each
    trace's calls squared. Read them with ``measures_rows``."""
    member, had, params = _membership(project_id, start, end, candidate)
    sums = ",\n            ".join(f"{sql} AS {name}" for name, sql in _SUMS)
    none = ", ".join(f"0.0 AS {name}" for name, _ in _SUMS)
    measured = ("llm_calls", "span_n", "out_tokens", "errored")
    sql = f"""
    WITH runs AS ({_runs_sql(member, had, _MEASURES, *measured)}
    )
    SELECT * FROM (
        SELECT 'side' AS part, day, had, '' AS tool, count() AS traces,
            {sums},
            0.0 AS calls, 0.0 AS calls_sq
        FROM runs
        GROUP BY day, had
        UNION ALL
        SELECT 'tool' AS part, day, had, tool, toUInt64(0) AS traces,
            {none},
            sum(n) AS calls, sum(n * n) AS calls_sq
        FROM (
            SELECT runs.day AS day, runs.had AS had, used.tool AS tool,
                used.n AS n
            FROM (
                SELECT trace_id, ifNull(name, '') AS tool, toFloat64(calls) AS n
                FROM (
                    SELECT trace_id, name, count() AS calls
                    FROM spans
                    WHERE {SPAN_SCOPE} AND {IS_TOOL}
                    GROUP BY trace_id, name
                ) AS called
            ) AS used
            INNER JOIN runs ON runs.trace_id = used.trace_id
        ) AS sided
        GROUP BY day, had, tool
    ) AS parts
    ORDER BY day, had, part, tool{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def measures_rows(rows: Iterable[Mapping[str, Any]]) -> list[Row]:
    """One row per ``day`` and ``had``: the sums, and ``tool_sum`` and
    ``tool_sq`` as ``(names, values)``, the names in one order."""
    sides: dict[tuple[datetime, bool], Row] = {}
    tools: dict[tuple[datetime, bool], list[Row]] = {}
    for row in timed_rows(rows, ("day",)):
        key = (row["day"], bool(row["had"]))
        if row["part"] == "tool":
            tools.setdefault(key, []).append(row)
            continue
        sides[key] = {
            "day": row["day"],
            "had": key[1],
            "traces": int(row["traces"]),
            **{name: float(row[name]) for name, _ in _SUMS},
        }
    for key, side in sides.items():
        used = sorted(tools.get(key, ()), key=lambda row: row["tool"])
        names = [row["tool"] for row in used]
        side["tool_sum"] = (names, [float(row["calls"]) for row in used])
        side["tool_sq"] = (names, [float(row["calls_sq"]) for row in used])
    return [sides[key] for key in sorted(sides)]


# -- paths ------------------------------------------------------------------------


def path_query(project_id, start, end, candidate, days) -> Statement:
    """Each side's most common path on ``days`` (UTC dates, YYYY-MM-DD), one
    row per step of it. A path is the names of the trace's root span's direct
    children and of every tool span under them, however deep (a tool an LLM
    call ran), in start order, its first ``MAX_STEPS``: the steps a run took,
    tool calls included. It is truncated when the run has more steps, and runs
    group by path and that flag, so a run of exactly ``MAX_STEPS`` steps never
    pools with a longer one. A trace whose root started before the window, or
    with no step under its root, has none.

    ``step_ms`` is the step's median ``duration_ms`` over the path's runs (the
    upper middle value of an even count; 0 where the spans recorded no time).
    Read the rows with ``path_rows``."""
    member, had, params = _membership(project_id, start, end, candidate)
    params["days"] = list(days)
    sql = f"""
    WITH {_LIVE}, runs AS (
        SELECT trace_id, had, root_id
        FROM ({_runs_sql(member, had, _CELL, "root_id", "roots")}
        ) AS compared
        WHERE roots > 0 AND {_DAYS} IN {{days:Array(String)}}
    ), stepped AS (
        SELECT trace_id, had, groupArraySorted({MAX_STEPS + 1})(
            tuple(start_ns, step_name, step_ms)) AS steps
        FROM (
            SELECT live.trace_id AS trace_id, runs.had AS had,
                live.start_ns AS start_ns, live.span_name AS step_name,
                live.duration_ms AS step_ms
            FROM live
            INNER JOIN runs ON runs.trace_id = live.trace_id
            WHERE live.parent != ''
              AND (live.is_tool = 1 OR live.parent = runs.root_id)
        ) AS under
        GROUP BY trace_id, had
    ), named AS (
        SELECT had, length(steps) > {MAX_STEPS} AS truncated,
            arraySlice(arrayMap(step -> tupleElement(step, 2), steps),
                1, {MAX_STEPS}) AS path,
            arraySlice(arrayMap(step -> tupleElement(step, 3), steps),
                1, {MAX_STEPS}) AS times
        FROM stepped
    ), keyed AS (
        SELECT had, truncated, toJSONString(path) AS path_key, path, times
        FROM named
    ), best AS (
        SELECT had, truncated, path_key, traces FROM (
            SELECT had, truncated, path_key, traces,
                row_number() OVER (PARTITION BY had
                    ORDER BY traces DESC, path, truncated) AS place
            FROM (
                SELECT had, truncated, path_key, path, count() AS traces
                FROM keyed
                GROUP BY had, truncated, path_key, path
            ) AS counted
        ) AS ranked
        WHERE place = 1
    )
    SELECT had, truncated, traces, place, step_name,
        quantileExact(0.5)(step_ms) AS step_ms
    FROM (
        SELECT keyed.had AS had, keyed.truncated AS truncated,
            best.traces AS traces, arrayJoin(arrayEnumerate(keyed.path)) AS place,
            arrayJoin(keyed.path) AS step_name, arrayJoin(keyed.times) AS step_ms
        FROM keyed
        INNER JOIN best ON best.had = keyed.had
            AND best.truncated = keyed.truncated
            AND best.path_key = keyed.path_key
    ) AS steps
    GROUP BY had, truncated, traces, place, step_name
    ORDER BY had, place{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def path_rows(rows: Iterable[Mapping[str, Any]]) -> list[Row]:
    """One row per side with a path: ``had``, ``path``, ``truncated``,
    ``traces`` and ``step_ms`` in step order, the side with more runs first."""
    sides: dict[bool, Row] = {}
    for row in sorted(timed_rows(rows, ()), key=lambda row: int(row["place"])):
        side = sides.setdefault(
            bool(row["had"]),
            {
                "had": bool(row["had"]),
                "path": [],
                "truncated": bool(row["truncated"]),
                "traces": int(row["traces"]),
                "step_ms": [],
            },
        )
        side["path"].append(row["step_name"])
        side["step_ms"].append(float(row["step_ms"] or 0))
    return sorted(sides.values(), key=lambda side: (-side["traces"], side["path"]))


# -- matched pairs ------------------------------------------------------------------


def _failed_by_eval_sql(as_of: datetime | None, config_id: Any, params: Params) -> str:
    """Per scored trace, whether the eval failed it: each target the eval
    scored on the trace (the trace, or one of its spans) counts by its newest
    completed score, by creation time and then log id, and the run failed when
    one of them failed. Scores are read from the window's start up to
    ``as_of``."""
    params["config_id"] = str(config_id)
    # The window keeps rows made at ``as_of`` itself.
    params["as_of_ns"] = to_ns(as_of or datetime.now(UTC)) + 1000
    return f"""
        SELECT eval_trace, if(countIf(NOT passed) > 0, 1, 0) AS failed
        FROM (
            SELECT eval_trace, eval_span,
                argMax(output_bool, tuple(created_ns, log_id)) AS passed
            FROM {eval_rows_sql(eval_window_sql(end="as_of_ns"))} AS scored
            WHERE {EVAL_COUNTED[PASS_FAIL]} AND eval_trace != ''
            GROUP BY eval_trace, eval_span
        ) AS targets
        GROUP BY eval_trace"""  # noqa: S608 - fragments built in code; values are bound


def pairs_query(
    project_id, start, end, candidate, days, eval_config_id=None, as_of=None
) -> Statement:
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
    eval failed it (``_failed_by_eval_sql``); a run the eval did not score is
    then not paired. ``as_of`` is now when not given.
    """
    member, had, params = _membership(project_id, start, end, candidate)
    params["days"] = list(days)
    params["pairs"] = MAX_PAIRS
    cell = ("root_service", "entry", "tool", "roots", "errored")
    runs = f"""
            SELECT trace_id, had, day, root_service AS service, entry, tool,
                errored AS failed
            FROM ({_runs_sql(member, had, _CELL, *cell)}
            ) AS compared
            WHERE roots > 0 AND {_DAYS} IN {{days:Array(String)}}"""  # noqa: S608
    if eval_config_id is not None:
        runs = f"""
            SELECT unscored.trace_id AS trace_id, unscored.had AS had,
                unscored.day AS day, unscored.service AS service,
                unscored.entry AS entry, unscored.tool AS tool,
                scores.failed AS failed
            FROM ({runs}
            ) AS unscored
            INNER JOIN ({_failed_by_eval_sql(as_of, eval_config_id, params)}
            ) AS scores ON scores.eval_trace = unscored.trace_id"""  # noqa: S608
    sql = f"""
    WITH {_LIVE}
    SELECT day, a_trace, a_failed, b_trace, b_failed,
        cityHash64(b_trace) AS pair_hash
    FROM (
        SELECT day, service, entry, tool, slot,
            anyIf(trace_id, NOT had) AS a_trace,
            anyIf(failed, NOT had) AS a_failed,
            anyIf(trace_id, had) AS b_trace,
            anyIf(failed, had) AS b_failed
        FROM (
            SELECT trace_id, had, day, service, entry, tool, failed,
                row_number() OVER (
                    PARTITION BY day, service, entry, tool, had
                    ORDER BY cityHash64(trace_id), trace_id
                ) AS slot
            FROM ({runs}
            ) AS runs
        ) AS ranked
        GROUP BY day, service, entry, tool, slot
        HAVING count() = 2
    ) AS paired
    ORDER BY pair_hash, b_trace
    LIMIT {{pairs:UInt64}}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def pairs_rows(rows) -> list[Row]:
    return timed_rows(rows, ("day",), cap=MAX_PAIRS)


# -- transcripts and the units still there ----------------------------------------


def transcript_query(project_id, start, end, trace_ids) -> Statement:
    """The first ``MAX_TRANSCRIPT_SPANS`` live LLM and tool spans of each of
    ``trace_ids`` in the window, in start order: per span its ``trace_id``,
    ``observation_type``, the session it records (``trace_session_id``, or
    NULL) and the first ``MAX_TEXT_CHARS`` characters of its input
    (``input_text``) and output (``output_text``). TrajectDB stores the text
    itself, so there is no reference to resolve afterwards."""
    params = bounded_params(project_id, start, end)
    params["trace_ids"] = [str(trace) for trace in trace_ids]
    params["chars"] = MAX_TEXT_CHARS
    sql = f"""
    SELECT trace_id, observation_type,
        nullIf(trace_session_id, '') AS trace_session_id,
        substringUTF8(ifNull(input, ''), 1, {{chars:UInt64}}) AS input_text,
        substringUTF8(ifNull(output, ''), 1, {{chars:UInt64}}) AS output_text
    FROM (
        SELECT trace_id, span_id, start_ns, observation_type, trace_session_id,
            input, output,
            row_number() OVER (PARTITION BY trace_id
                ORDER BY start_ns, span_id) AS place
        FROM spans
        WHERE {SPAN_SCOPE} AND trace_id IN {{trace_ids:Array(String)}}
          AND ({IS_LLM} OR {IS_TOOL})
    ) AS spoken
    WHERE place <= {MAX_TRANSCRIPT_SPANS}
    ORDER BY trace_id, place{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def units_present_query(
    project_id, start, end, unit_ids, *, sessions: bool
) -> Statement:
    """Which of ``unit_ids`` (session ids with ``sessions``, else trace ids)
    have a live span in the whole UTC hours the window touches: one ``unit``
    row each. It reads ids only, never span text."""
    params = touched_hours(bounded_params(project_id, start, end))
    params["unit_ids"] = [str(unit) for unit in unit_ids]
    column = "trace_session_id" if sessions else "trace_id"
    sql = f"""
    SELECT DISTINCT {column} AS unit
    FROM spans
    WHERE {SPAN_SCOPE} AND {column} IN {{unit_ids:Array(String)}}
    ORDER BY unit{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def arrival_query(project_id, start, end, trace_ids) -> Statement:
    """When each of ``trace_ids`` first arrived: per trace with a live span in
    the whole UTC hours the window touches, its ``trace_id`` and the earliest
    arrival of its spans (``arrived``).

    TrajectDB keeps one state of a span, and with it only when that state was
    written (``ingested_at_ns``; ``_version`` for rows imported without it). A
    span sent again therefore reads as arriving then, and a trace whose every
    span was sent again reads later than it first arrived."""
    params = touched_hours(bounded_params(project_id, start, end))
    params["trace_ids"] = [str(trace) for trace in trace_ids]
    sql = f"""
    SELECT trace_id,
        min(if(ingested_at_ns > 0, ingested_at_ns, _version)) AS arrived
    FROM spans
    WHERE {SPAN_SCOPE} AND trace_id IN {{trace_ids:Array(String)}}
    GROUP BY trace_id
    ORDER BY trace_id{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def arrival_rows(rows) -> list[Row]:
    return timed_rows(rows, ("arrived",))


__all__ = [
    "KINDS",
    "MAX_PAIRS",
    "MAX_STEPS",
    "MAX_TEXT_CHARS",
    "MAX_TRANSCRIPT_SPANS",
    "MODEL",
    "PROMPT",
    "arrival_query",
    "arrival_rows",
    "measures_query",
    "measures_rows",
    "pairs_query",
    "pairs_rows",
    "path_query",
    "path_rows",
    "transcript_query",
    "units_present_query",
]
