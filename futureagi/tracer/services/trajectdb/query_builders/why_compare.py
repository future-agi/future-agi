"""Read-only same-days comparisons for change explanations: a metric for the
traces that ran a prompt version or model against the traces that did not.

The prompt versions and models a trace ran are those of its LLM spans, never
its root span's, so an eval scored on a trace whose root is an agent or chain
span still finds the version its LLM span ran. Only spans linked to a version
(``prompt_version``) count: a span that names its template and version only in
its attributes adds no version to its trace, so a version whose spans arrive
unlinked can come back with an empty or partial group. Reads are bounded by
project and window, over live spans and live, completed eval rows.

TrajectDB has no ``sumMap``, no ``uniqExactIf ... OVER`` and no named
``WINDOW``. The statement therefore returns three kinds of row (``part``): the
cells of the comparison, each cell's items by UTC hour, and the most frequent
sets each side ran. ``compare_rows`` puts them back into one row per cell.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from tracer.services.trajectdb.query_builders.why_decompose import (
    USAGE_COLUMNS,
    usage_ctes,
)
from tracer.services.trajectdb.query_builders.why_events import (
    DAY_NS,
    EVAL_COUNTED,
    EVAL_ROW_VALUES,
    HOUR_NS,
    IS_TOOL,
    STATEMENT_BOUNDS,
    Row,
    Statement,
    any_of_sql,
    bounded_params,
    bucket_sql,
    eval_rows_sql,
    eval_window_sql,
    ran_models,
    ran_sql,
    span_scope_sql,
    timed_rows,
    to_ns,
)

PROMPT = "prompt"
MODEL = "model"
# A release, by the name the spans' ``release`` column holds (written from
# ``service.version``, ``release`` or ``langfuse.release``). Every span of a
# trace names it, not only its LLM spans.
RELEASE = "release"
KINDS = (PROMPT, MODEL, RELEASE)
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
    kind: f"arrayStringConcat(arraySort({values}), ', ')"
    for kind, values in _ARRAYS.items()
}
_NONE = "CAST([] AS Array(String))"
# What a cell sums over its traces: the name a caller reads, and the sum.
_SUMS = (
    ("m_sum", "sum(items)"),
    ("y_sum", "sum(total)"),
    ("m_sq", "sum(items * items)"),
    ("y_sq", "sum(total * total)"),
    ("ym_sum", "sum(total * items)"),
    ("e_sum", "sum(errored)"),
    ("s_sum", "sum(span_n)"),
    ("c_sum", "sum(cost_sum)"),
    ("l_sum", "sum(latency_root)"),
    ("r_sum", "sum(rooted)"),
    ("g_sum", "sum(llm_n)"),
    ("o_sum", "sum(output_tokens_sum)"),
    ("t_sum", "sum(tool_n)"),
)
_MEASURES = (
    "errored",
    "span_n",
    "cost_sum",
    "latency_root",
    "rooted",
    "llm_n",
    "output_tokens_sum",
    "tool_n",
)
_HOURS = "Array(Tuple(Int64, Float64, UInt64, UInt64))"


def dimension_column(dimension) -> str:
    return DAY if dimension == DAY else f"{dimension}_set"


def _ran_ctes(start: str) -> str:
    """CTEs that end in ``ran``: per trace with a live span in the window, the
    versions, models and releases it ran, its spans, errored spans and cost,
    its root span's latency and whether it has a root in the window
    (``rooted``; a trace without one adds no latency), its LLM and tool spans,
    and its output tokens. Tokens follow the trace usage rule, so a wrapper
    span that repeats its LLM spans' usage is not counted twice.

    The spans are read whole once, as the narrow ``live``."""
    scope = span_scope_sql(start)
    return f"""live AS (
        SELECT {USAGE_COLUMNS}, duration_ms,
            ifNull(release, '') AS release_name, if({IS_TOOL}, 1, 0) AS is_tool,
            if(status = 'ERROR', 1, 0) AS is_error
        FROM spans
        WHERE {scope}
    ), {usage_ctes()}, sized AS (
        SELECT trace_id, {bucket_sql(DAY_NS, "min(start_ns)")} AS first_day,
            groupUniqArrayIf(release_name, release_name != '') AS releases,
            toFloat64(sum(is_error)) AS errored, toFloat64(count()) AS span_n,
            sum(cost) AS cost_sum,
            ifNull(argMinIf(duration_ms, tuple(start_ns, span_id), parent = ''),
                0.0) AS latency_root,
            if(countIf(parent = '') > 0, 1.0, 0.0) AS rooted,
            toFloat64(sum(is_llm)) AS llm_n, toFloat64(sum(is_tool)) AS tool_n
        FROM live
        GROUP BY trace_id
    ), ran AS (
        SELECT sized.trace_id AS trace_id, sized.first_day AS first_day,
            ifNull(called.prompts, {_NONE}) AS prompts,
            ifNull(called.models, {_NONE}) AS models, sized.releases AS releases,
            sized.errored AS errored, sized.span_n AS span_n,
            sized.cost_sum AS cost_sum, sized.latency_root AS latency_root,
            sized.rooted AS rooted, sized.llm_n AS llm_n,
            toFloat64(ifNull(trace_usage.used_output, 0)) AS output_tokens_sum,
            sized.tool_n AS tool_n
        FROM sized
        LEFT JOIN {ran_sql(scope)} AS called ON called.ran_trace = sized.trace_id
        LEFT JOIN trace_usage ON trace_usage.used_trace = sized.trace_id
    )"""  # noqa: S608 - fragments built in code; values are bound


def _span_traces() -> tuple[str, str]:
    """``(per trace, per trace and hour)`` of a span metric: every live span
    of the window is an item, 100 when it errored."""
    traces = f"""
        SELECT trace_id AS trace, first_day AS day, 0 AS session_row,
            errored * 100 AS total, span_n AS items,
            prompts, models, releases, {", ".join(_MEASURES)}
        FROM ran"""  # noqa: S608 - fragments built in code; values are bound
    hours = f"""
        SELECT trace_id AS trace, {bucket_sql(HOUR_NS)} AS hour,
            sum(is_error * 100.0) AS total, count() AS items
        FROM live
        GROUP BY trace, hour"""  # noqa: S608 - fragments built in code; values are bound
    return traces, hours


def _eval_traces(output) -> tuple[str, str]:
    """``(per trace, per trace and hour)`` of an eval metric: eval row ->
    trace -> the versions and models of the trace's LLM spans.

    Only the rows the series counts (``EVAL_COUNTED``) are read, a pass/fail
    verdict as 100 or 0 and a score times 100. A trace with no span in range
    keeps its rows with no versions or models, so they stay in the metric's
    whole but in neither group. Rows with no trace, as a session eval writes,
    come as one row of their own (``session_row`` 1), so the comparison can
    count them and leave them out of both groups and the whole."""
    rows = f"""
            SELECT eval_trace AS trace, created_ns,
                {EVAL_ROW_VALUES[output]} AS item
            FROM {eval_rows_sql(eval_window_sql())} AS stored
            WHERE {EVAL_COUNTED[output]}"""  # noqa: S608
    measures = ",\n            ".join(
        f"ifNull(ran.{name}, 0.0) AS {name}" for name in _MEASURES
    )
    traces = f"""
        SELECT scored.trace AS trace, scored.day AS day,
            if(scored.trace = '', 1, 0) AS session_row,
            scored.total AS total, scored.items AS items,
            ifNull(ran.prompts, {_NONE}) AS prompts,
            ifNull(ran.models, {_NONE}) AS models,
            ifNull(ran.releases, {_NONE}) AS releases,
            {measures}
        FROM (
            SELECT trace, {bucket_sql(DAY_NS, "min(created_ns)")} AS day,
                sum(item) AS total, toFloat64(count()) AS items
            FROM ({rows}) AS counted
            GROUP BY trace
        ) AS scored
        LEFT JOIN ran ON ran.trace_id = scored.trace"""  # noqa: S608
    hours = f"""
        SELECT trace, {bucket_sql(HOUR_NS, "created_ns")} AS hour,
            sum(item) AS total, count() AS items
        FROM ({rows}) AS counted
        GROUP BY trace, hour"""  # noqa: S608 - fragments built in code; values are bound
    return traces, hours


def _ran(kind, key, values, start, end) -> Statement:
    """Whether a trace ran one of ``values``, and the params, named by ``key``:
    a model by its name with or without the provider, as the model lane counts
    both as one model unless two providers serve it."""
    if kind == MODEL:
        return ran_models(key, values, start, end)
    return any_of_sql(_ARRAYS[kind], key), {key: [str(value) for value in values]}


def compare_query(project_id, metric, start, end, candidate, dims) -> Statement:
    """The comparison's cells, one per UTC ``day``, side and level of ``dims``.

    A trace is compared (``member``) when it ran the candidate (``had``) or,
    for a prompt, another version of the candidate's template (``peers``); for
    a model, any model; for a release, any release. A trace that ran a model
    or a release first seen after the candidate (``later``), and not the
    candidate, is not.

    A trace's ``own`` hours tell the candidate's own lane ran: for a model that
    names the one it took the place of (``replaces``), a trace on either or on
    one that came after them (``successors``), as any other model may be
    another agent's; else one of either group or on a ``later`` one.

    Read the rows with ``compare_rows``."""
    params = bounded_params(project_id, start, end)
    kind = candidate["kind"]
    had, names = _ran(kind, "value", [candidate["value"]], start, end)
    params.update(names)
    scan_start = "start_ns"
    if metric["type"] == "eval_metric":
        scan_start = "trace_start_ns"
        traces, hours = _eval_traces(metric["output"])
        params["config_id"] = str(metric["id"])
        params["trace_start_ns"] = to_ns(start - TRACE_LOOKBACK)
    else:
        traces, hours = _span_traces()

    member = f"notEmpty({_ARRAYS[kind]})"
    own = "member = 1"
    if kind == PROMPT:
        peers, names = _ran(kind, "peers", candidate.get("peers", ()), start, end)
        params.update(names)
        member = f"({had} OR {peers})"
    elif candidate.get("later"):
        later, names = _ran(kind, "later", candidate["later"], start, end)
        params.update(names)
        member = f"({member} AND ({had} OR NOT {later}))"
        own = f"(member = 1 OR {later})"
    if kind == MODEL and candidate.get("replaces"):
        lane = [
            candidate["value"],
            candidate["replaces"],
            *candidate.get("successors", ()),
        ]
        own, names = ran_models("own_models", lane, start, end)
        params.update(names)

    sets = [dimension_column(dim) for dim in dims if dim != DAY]
    levels = "".join(
        f"if(member = 1, {_SETS[dim]}, '') AS {dimension_column(dim)}, "
        for dim in dims
        if dim != DAY
    )
    keys = ", ".join(["day", "member", "had", "session_row", *sets])
    cell = ", ".join(f"labelled.{key} AS {key}" for key in keys.split(", "))
    no_cell = ", ".join(
        [
            "toInt64(0) AS day, 0 AS member, 0 AS had, 0 AS session_row",
            *(f"'' AS {column}" for column in sets),
        ]
    )
    sums = ", ".join(f"{sql} AS {name}" for name, sql in _SUMS)
    no_sums = ", ".join(f"0.0 AS {name}" for name, _ in _SUMS)
    no_hours = f"CAST([], '{_HOURS}') AS hours"
    no_level = "'' AS own_level, toUInt64(0) AS with_n, toUInt64(0) AS without_n"
    params["side_levels"] = MAX_SIDE_LEVELS
    sql = f"""
    WITH {_ran_ctes(scan_start)}, placed AS (
        SELECT *, if({member}, 1, 0) AS member, if({had}, 1, 0) AS had
        FROM ({traces}
        ) AS per_trace
    ), labelled AS (
        SELECT trace, day, session_row, total, items, {", ".join(_MEASURES)},
            member, had, {levels}{_SETS[kind]} AS own_level,
            if({own}, 1, 0) AS own
        FROM placed
    ), shared AS (
        SELECT day AS shared_day FROM labelled
        WHERE member = 1 AND session_row = 0 AND items > 0
        GROUP BY day HAVING uniqExact(had) = 2
    ), leveled AS (
        SELECT own_level, countIf(had = 1) AS with_n, countIf(had = 0) AS without_n
        FROM labelled
        WHERE member = 1 AND day IN (SELECT shared_day FROM shared)
        GROUP BY own_level
    )
    SELECT * FROM (
        SELECT 'cell' AS part, {keys}, count() AS traces, {sums}, {no_hours},
            {no_level}
        FROM labelled
        GROUP BY {keys}
        UNION ALL
        SELECT 'hours' AS part, {keys}, toUInt64(0) AS traces, {no_sums},
            groupArray(tuple(hour, total, items, own_items)) AS hours, {no_level}
        FROM (
            SELECT {cell}, by_hour.hour AS hour, sum(by_hour.total) AS total,
                sum(by_hour.items) AS items,
                sumIf(by_hour.items, labelled.own = 1) AS own_items
            FROM ({hours}
            ) AS by_hour
            INNER JOIN labelled ON labelled.trace = by_hour.trace
            GROUP BY {keys}, hour
        ) AS hourly
        GROUP BY {keys}
        UNION ALL
        SELECT 'level' AS part, {no_cell}, toUInt64(0) AS traces, {no_sums},
            {no_hours}, own_level, with_n, without_n
        FROM (
            SELECT own_level, with_n, without_n,
                row_number() OVER (ORDER BY with_n DESC, own_level) AS with_rank,
                row_number() OVER (ORDER BY without_n DESC, own_level)
                    AS without_rank
            FROM leveled
        ) AS ranked
        WHERE (with_n > 0 AND with_rank <= {{side_levels:UInt64}})
           OR (without_n > 0 AND without_rank <= {{side_levels:UInt64}})
    ) AS parts
    ORDER BY part, {keys}, own_level{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def _by_hour(hours: Iterable[Any], *fields: int) -> tuple[list, ...]:
    """``(unix hours, field, ...)`` over the hours whose last field counts
    anything, in time order."""
    kept = sorted(hour for hour in hours if hour[fields[-1]])
    return (
        [int(hour[0]) // 1_000_000_000 for hour in kept],
        *([hour[field] for hour in kept] for field in fields),
    )


def compare_rows(rows: Iterable[Mapping[str, Any]]) -> list[Row]:
    """One row per cell, in the order of its day: ``day``, ``member``, ``had``,
    ``session_row``, a ``<dimension>_set`` per balance dimension, ``traces``
    and the sums over them, and

    * ``item_hours`` ``(unix hours, items)``, and ``own_hours``, those of the
      traces that tell the candidate's own lane ran;
    * ``control_hours`` ``(unix hours, totals, items)`` on a day both sides
      ran, in the cells of the side without the change, else empty;
    * ``side_levels``, ``(set, traces with, traces without)`` of the sets each
      side ran most on those days, all of them on one of the compared cells.
    """
    found = timed_rows(rows, ("day",))
    hours = {_cell_key(row): row["hours"] for row in found if row["part"] == "hours"}
    levels = [
        (row["own_level"], int(row["with_n"]), int(row["without_n"]))
        for row in found
        if row["part"] == "level"
    ]
    cells = [row for row in found if row["part"] == "cell"]
    sides: dict[datetime, set[bool]] = {}
    for cell in cells:
        if cell["member"] and not cell["session_row"] and cell["m_sum"] > 0:
            sides.setdefault(cell["day"], set()).add(bool(cell["had"]))
    shared = {day for day, ran in sides.items() if len(ran) == 2}

    folded: list[Row] = []
    for cell in cells:
        spent = hours.get(_cell_key(cell), ())
        compared = bool(cell["member"]) and cell["day"] in shared
        control = compared and not cell["had"] and not cell["session_row"]
        row = {
            key: value
            for key, value in cell.items()
            if key not in {"part", "hours", "own_level", "with_n", "without_n"}
        }
        for flag in ("member", "had", "session_row"):
            row[flag] = bool(row[flag])
        row["item_hours"] = _by_hour(spent, 2)
        row["own_hours"] = _by_hour(spent, 3)
        row["control_hours"] = _by_hour(spent if control else (), 1, 2)
        row["side_levels"] = levels if compared else []
        if compared:
            levels = []
        folded.append(row)
    return folded


def _cell_key(row: Mapping[str, Any]) -> tuple:
    sets = sorted(key for key in row if key.endswith("_set"))
    return tuple(row[key] for key in ("day", "member", "had", "session_row", *sets))


__all__ = [
    "DAY",
    "DIMENSIONS",
    "KINDS",
    "MAX_SIDE_LEVELS",
    "MODEL",
    "PROMPT",
    "RELEASE",
    "SYSTEM_METRICS",
    "TRACE_LOOKBACK",
    "compare_query",
    "compare_rows",
    "dimension_column",
]
