"""Usage and capture-coverage expressions for native TrajectDB spans."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict

from tracer.services.trajectdb.span_reader import (
    REPORTED_TOKENS_SUM,
    repeated_summary_ids,
)

from .why_decompose import SUMMARY_NAME, usage_ctes
from .why_decompose import USAGE_COLUMNS as LIVE_USAGE_COLUMNS

USAGE_COLUMNS = ("cost_usd", "total_tokens", "input_tokens", "output_tokens")


class CaptureCoverage(TypedDict):
    scope: Literal["observed_requests"]
    source_summary_present: bool
    request_count: int
    coverage_unknown: bool
    known_cost: int
    unknown_cost: int
    total: int


def is_usage_summary_candidate(span: Mapping[str, Any]) -> bool:
    return span.get("name") == SUMMARY_NAME


def usage_span(span: Mapping[str, Any]) -> dict[str, Any]:
    """A span of a trace detail, or ``vars`` of a ``TrajectDbSpan``, under the
    names ``span_reader.repeated_summary_ids`` reads."""
    attributes = span.get("attrs_string") or span.get("span_attributes") or {}
    kind = span.get("observation_type") or span.get("kind") or ""
    cost = span.get("cost", span.get("cost_usd"))
    if attributes.get("fi.cost.kind") == "unknown":
        cost = None  # what is stored is a zero, which is not its price
    return {
        "id": str(span.get("id") or span.get("span_id") or ""),
        "parent_span_id": str(span.get("parent_span_id") or ""),
        "name": span.get("name") or "",
        "kind": str(kind).upper(),
        "cost": cost,
        "total_tokens": span.get("total_tokens") or 0,
        "prompt_tokens": span.get("prompt_tokens", span.get("input_tokens")) or 0,
        "completion_tokens": (
            span.get("completion_tokens", span.get("output_tokens")) or 0
        ),
        "operation": attributes.get("gen_ai.operation.name") or "",
        "contribution": attributes.get("fi.usage.contribution") or "",
        "usage_scope": attributes.get("fi.usage.scope") or "",
    }


def repeated_usage_summary_ids(spans: Sequence[Mapping[str, Any]]) -> set[str]:
    """The ids of the agent spans of one trace whose usage repeats that of the
    model calls below them. A model call can share such an id: it still counts.

    The rule is the one the lists and the trace page use."""
    return repeated_summary_ids([usage_span(span) for span in spans])


def usage_coverage_sql(*, alias: str = "s", include_summary: bool = True, **_: Any) -> str:
    known = f"({alias}.cost_unknown = 0 AND ({alias}.cost_usd != 0 OR {alias}.input_tokens > 0 OR {alias}.output_tokens > 0 OR {alias}.total_tokens > 0))"
    if include_summary:
        known = f"({known} OR {alias}.name = '{SUMMARY_NAME}')"
    return f"if({known}, 1, 0)"


def ordered_float_sum_sql(values: str) -> str:
    """TrajectDB has a scalar ``sumKahan`` aggregate, no arrayReduce variant."""
    return f"sumKahan({values})"


def deterministic_sum_sql(expr: str) -> str:
    return f"sumKahan({expr})"


def usage_rows_sql(where: str) -> str:
    """One row per trace of the spans that ``where`` selects, with the usage that
    counts: ``trace_id``, ``cost_usd``, ``input_tokens``, ``output_tokens`` and
    ``cost_unknown``.

    An agent span repeats what the model calls under it used. The rule that
    leaves it out is ``why_decompose.usage_ctes``, the one the change
    explanations use. A trace of which no span counts has no row.
    """
    return f"""(
        WITH live AS (
            SELECT {LIVE_USAGE_COLUMNS} FROM spans WHERE {where} AND trace_id != ''
        ), {usage_ctes()}
        SELECT used_trace AS trace_id, used_cost AS cost_usd,
            used_input AS input_tokens, used_output AS output_tokens, cost_unknown
        FROM trace_usage
    )"""  # noqa: S608 - fragments built in code; values are bound


_COUNTS = (
    "(attributes['fi.usage.contribution'] IS NULL "
    "OR attributes['fi.usage.contribution'] != 'none')"
)
# An agent span with usage that may repeat what the calls under it used.
_WRAPPER = (
    f"kind != 'LLM' AND (name = '{SUMMARY_NAME}' "
    "OR attributes['gen_ai.operation.name'] = 'invoke_agent') "
    f"AND (cost_usd != 0 OR input_tokens > 0 OR output_tokens > 0) AND {_COUNTS}"
)
_USAGE_KEYS = "project_id AS u_project_id, trace_id AS u_trace_id"
# What the proof reads of a span. Read plain and computed on outside: a function
# next to ``FROM spans`` would read every span whole, also those of no wrapper.
_PROOF_ATTRIBUTES = {
    "attributes['fi.usage.contribution']": "raw_contribution",
    "attributes['gen_ai.operation.name']": "raw_operation",
    "attributes['fi.usage.scope']": "raw_scope",
}
_NEVER_NS = 9_000_000_000_000_000_000
# The spans to prove are read by their ids while they are at most one in so many
# of the scope. A span found by its id takes about four times what one takes in a
# read of a whole time range, so past that share the range is quicker.
_BY_ID_SHARE = 4


def _live_usage_columns(*, single_project: bool = False) -> str:
    """``LIVE_USAGE_COLUMNS`` over the plain read, a trace keyed by its project
    (or plain ``trace_id`` when ``single_project``)."""
    columns = LIVE_USAGE_COLUMNS
    for attribute, name in _PROOF_ATTRIBUTES.items():
        columns = columns.replace(attribute, name)
    if single_project:
        return columns
    return columns.replace("trace_id,", "concat(project_id, '|', trace_id) AS trace_id,", 1)


_PROVEN = {
    "cost_usd": "used_cost",
    "input_tokens": "used_input",
    "output_tokens": "used_output",
    "total_tokens": "used_input + used_output",
}


def trace_totals_sql(
    columns: Sequence[str],
    scope: str,
    *,
    single_project: bool = False,
    plain_scope: str | None = None,
) -> str:
    """``(u_project_id, u_trace_id, u_<column>..., unpriced)`` of every trace of
    ``scope``, a predicate over ``spans``: the sum of each of ``columns``, which
    are ``USAGE_COLUMNS``, over the spans whose usage counts, and whether the
    price of one of them is unknown. The same numbers as
    ``span_reader.billable_spans``.

    Which agent spans repeat their calls needs the parents, and those are slow
    to read. Two sums settle most traces without them. When every agent span of
    a trace used what all its model calls used together, each repeats them. When
    one used more than all the other spans of the trace, none does. Only the
    traces between, such as those of several agents, are proven by
    ``usage_ctes``, and only their spans are read for it, or the time they cover
    when they are a good part of the scope (``_BY_ID_SHARE``). A span of another
    trace among them changes nothing: only the traces between take the proof.

    When ``single_project`` is true, ``scope`` covers one project and every
    ``GROUP BY`` collapses to single-key ``GROUP BY u_trace_id`` so TrajectDB
    stays on its Path 4.6 adjacent-run-cached TraceId aggregator.
    """
    if not columns or not set(columns) <= set(USAGE_COLUMNS):
        raise ValueError(f"not usage columns: {columns!r}")
    sums = ", ".join(f"sum({column}) AS m_{column}" for column in columns)
    has_total_tokens = "total_tokens" in columns
    group_by = "u_trace_id" if single_project else "u_project_id, u_trace_id"

    def grouped(
        cols: str,
        where: str = "",
        *,
        with_project: bool = False,
        lead: str = "",
    ) -> str:
        if single_project:
            keys = "any(project_id) AS u_project_id, trace_id AS u_trace_id" if with_project else "trace_id AS u_trace_id"
        else:
            keys = _USAGE_KEYS
        head = f"{lead} AND " if lead else ""
        extra = f" AND {where}" if where else ""
        return (
            f"SELECT {keys}, {cols} FROM spans "  # noqa: S608
            f"WHERE {head}{scope}{extra} GROUP BY {group_by}"
        )

    def join_on(left: str, right: str) -> str:
        cond = f"{right}.u_trace_id = {left}.u_trace_id"
        if not single_project:
            cond += f" AND {right}.u_project_id = {left}.u_project_id"
        return cond

    def joined(relation: str, alias: str) -> str:
        return f"LEFT JOIN {relation} AS {alias} ON {join_on('a', alias)}"

    same = " AND ".join(
        f"w.{edge}_{part} = c.{part}"
        for edge in ("low", "high")
        for part in ("input", "output")
    )
    near = " AND ".join(
        f"abs(w.{edge}_cost - c.cost) <= greatest(abs(c.cost) * 1e-9, 1e-18)"
        for edge in ("low", "high")
    )
    proven = ", ".join(f"{_PROVEN[column]} AS m_{column}" for column in columns)
    reported_col = f", {REPORTED_TOKENS_SUM} AS reported" if has_total_tokens else ""

    def total(column: str) -> str:
        fast = f"a.m_{column} - ifNull(n.m_{column}, 0)"
        extra = " + a.reported" if column == "total_tokens" else ""
        return (
            f"multiIf(ifNull(j.repeats_calls, '') = 'some', ifNull(p.m_{column}, 0), "
            f"ifNull(j.repeats_calls, '') = 'all', {fast} - j.m_{column}, {fast})"
            f"{extra} AS u_{column}"
        )

    aside = grouped(sums, "attributes['fi.usage.contribution'] = 'none'")
    unpriced = grouped(
        "count() AS spans",
        "attributes['fi.cost.kind'] = 'unknown' AND (total_tokens > 0 "
        "OR kind = 'LLM' OR attributes['fi.usage.scope'] = 'turn') "
        f"AND {_COUNTS}",
    )
    raw = ", ".join(f"{sql} AS {name}" for sql, name in _PROOF_ATTRIBUTES.items())
    # Never place ``trace_id IN (...)`` next to ``parent_span_id`` in ``plain``:
    # TrajectDB scans every span against the set when a non-columnar column is
    # read alongside ``trace_id IN``. Callers narrowing ``scope`` by candidate
    # traces pass ``plain_scope`` without ``trace_id IN`` and always fetch the
    # small candidate set by ``span_id IN`` (skipping the full-range arm).
    read_scope = plain_scope or scope
    plain = (
        "SELECT project_id, trace_id, span_id, parent_span_id, name, kind, "  # noqa: S608
        f"start_ns, cost_usd, input_tokens, output_tokens, cost_unknown, {raw} "
        f"FROM spans WHERE {read_scope}"
    )
    unsettled = "FROM judged WHERE repeats_calls = 'some'"
    # One of the two reads below starts after every span. The ids are looked up
    # in a read of their own: ``trace_id IN`` next to the parent compares every
    # span with every trace, one after the other.
    by_id = (
        "1 = 1"
        if plain_scope is not None
        else f"{_BY_ID_SHARE} * sum(spans) <= (SELECT sum(spans) FROM every)"
    )
    # The key is taken apart again: a join ON something computed compares every
    # trace with every proven one.
    if single_project:
        by_key = (
            f"SELECT used_trace AS u_trace_id, {proven}, cost_unknown AS unpriced "  # noqa: S608
            "FROM trace_usage"
        )
        judged_keys = "w.u_trace_id AS u_trace_id"
    else:
        by_key = (
            "SELECT substring(used_trace, 1, position(used_trace, '|') - 1) "  # noqa: S608
            "AS u_project_id, substring(used_trace, position(used_trace, '|') + 1) "
            f"AS u_trace_id, {proven}, cost_unknown AS unpriced FROM trace_usage"
        )
        judged_keys = "w.u_project_id AS u_project_id, w.u_trace_id AS u_trace_id"
    # Gate ``calls`` on ``wrappers`` non-empty so projects with zero agent
    # wrappers never scan LLM spans at all.
    calls_lead = "(SELECT count() FROM wrappers) > 0"
    calls_where = (
        "kind = 'LLM' "
        f"AND start_ns >= (SELECT if(count() = 0, {_NEVER_NS}, 0) FROM wrappers) "
        "AND trace_id IN (SELECT u_trace_id FROM wrappers)"
    )
    return f"""(
        WITH every AS (
            {grouped(f"{sums}, sum(input_tokens) AS input, "
                     "sum(output_tokens) AS output, min(start_ns) AS first_ns, "
                     f"max(start_ns) AS last_ns, count() AS spans{reported_col}",
                     with_project=True)}
        ), wrappers AS (
            {grouped(f"{sums}, min(input_tokens) AS low_input, "
                     "max(input_tokens) AS high_input, min(output_tokens) AS low_output, "
                     "max(output_tokens) AS high_output, min(cost_usd) AS low_cost, "
                     "max(cost_usd) AS high_cost", _WRAPPER)}
        ), calls AS (
            {grouped("sum(input_tokens) AS input, sum(output_tokens) AS output, "
                     "sum(cost_usd) AS cost", calls_where, lead=calls_lead)}
        ), judged AS (
            SELECT {judged_keys},
                {", ".join(f"w.m_{column} AS m_{column}" for column in columns)},
                a.first_ns AS first_ns, a.last_ns AS last_ns, a.spans AS spans,
                multiIf(ifNull({same} AND {near}, false), 'all',
                    2 * w.low_input > a.input OR 2 * w.low_output > a.output, 'none',
                    'some') AS repeats_calls
            FROM wrappers AS w
            INNER JOIN every AS a ON {join_on("w", "a")}
            LEFT JOIN calls AS c ON {join_on("w", "c")}
        ), live AS (
            SELECT {_live_usage_columns(single_project=single_project)} FROM (
                {plain}
                    AND start_ns >= (SELECT if(count() = 0 OR NOT ({by_id}),
                        {_NEVER_NS}, min(first_ns)) {unsettled})
                    AND span_id IN (SELECT span_id FROM spans WHERE {scope}
                        AND trace_id IN (SELECT u_trace_id {unsettled}))
                UNION ALL
                {plain}
                    AND start_ns >= (SELECT if(count() = 0 OR ({by_id}),
                        {_NEVER_NS}, min(first_ns)) {unsettled})
                    AND start_ns <= (SELECT if(count() = 0, 0, max(last_ns))
                        {unsettled})
            ) AS plain
        ), {usage_ctes()}
        SELECT a.u_project_id AS u_project_id, a.u_trace_id AS u_trace_id,
            {", ".join(map(total, columns))},
            if(ifNull(j.repeats_calls, '') = 'some', ifNull(p.unpriced, 0),
                if(ifNull(x.spans, 0) > 0, 1, 0)) AS unpriced
        FROM every AS a
        {joined("judged", "j")}
        {joined(f"({aside})", "n")}
        {joined(f"({unpriced})", "x")}
        {joined(f"({by_key})", "p")}
    )"""  # noqa: S608 - fragments built in code; values are bound


def usage_aggregate_sql(*, alias: str = "", prefix: str = "", **_: Any) -> str:
    """Totals over ``usage_rows_sql``, never over ``spans``: there an agent span
    and the calls it wraps would both count."""
    p = prefix or alias
    p = f"{p}." if p and not p.endswith(".") else p
    return ",\n".join(
        (
            f"round(sum({p}cost_usd), 12) AS total_cost",
            f"sum({p}cost_unknown) AS unknown_cost_count",
            f"sum({p}input_tokens) + sum({p}output_tokens) AS total_tokens",
            f"sum({p}input_tokens) AS input_tokens",
            f"sum({p}output_tokens) AS output_tokens",
        )
    )


def capture_coverage_from_counts(
    known_cost: int = 0,
    unknown_cost: int = 0,
    total: int = 0,
    *,
    source_summary_present: bool = False,
    request_count: int = 0,
) -> CaptureCoverage | None:
    """Build the public coverage witness without inferring completeness."""
    if source_summary_present is False and request_count == 0 and known_cost == 0 and unknown_cost == 0 and total == 0:
        return None
    if source_summary_present:
        return {
            "scope": "observed_requests",
            "source_summary_present": True,
            "request_count": int(request_count),
            "coverage_unknown": True,
            "known_cost": int(known_cost),
            "unknown_cost": int(unknown_cost),
            "total": int(total),
        }
    return {
        "scope": "observed_requests",
        "source_summary_present": False,
        "request_count": int(request_count),
        "coverage_unknown": bool(unknown_cost),
        "known_cost": int(known_cost),
        "unknown_cost": int(unknown_cost),
        "total": int(total),
    }


def source_summary_sql(*, attrs: str = "attributes") -> str:
    return f"ifNull(JSONExtractString({attrs}, 'fi.usage.scope'), '')"


def repeated_usage_ids_sql(*, child_condition: str = "1") -> str:
    return f"SELECT span_id FROM spans WHERE ({child_condition}) GROUP BY span_id HAVING count() > 1"


__all__ = ["CaptureCoverage", "SUMMARY_NAME", "USAGE_COLUMNS", "trace_totals_sql", "usage_span", "capture_coverage_from_counts", "deterministic_sum_sql", "is_usage_summary_candidate", "ordered_float_sum_sql", "repeated_usage_ids_sql", "repeated_usage_summary_ids", "source_summary_sql", "usage_aggregate_sql", "usage_coverage_sql", "usage_rows_sql"]
