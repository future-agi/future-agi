"""The spans of chosen users, and which of their usage counts."""

from __future__ import annotations

import re

from tracer.services.trajectdb.writers.adapter import SEARCH_INDEX_TABLE

from .merged_ids import USER_REMAP, every_id_sql, has_id_sql
from .trace_usage import _BY_ID_SHARE, _PROOF_ATTRIBUTES, LIVE_USAGE_COLUMNS
from .why_decompose import SUMMARY_NAME, usage_ctes

_NEVER_NS = 9_000_000_000_000_000_000
_START_NS_BOUND_RE = re.compile(
    r"\s+AND\s+start_ns\s*(?:>=|<=|>|<)\s*\{[^}]+\}"
)
# ``LIVE_USAGE_COLUMNS`` over a plain read, which gives the attributes a name: a
# function next to ``FROM spans`` would read every span whole. The ids are named
# otherwise too: a join on two columns, one of them called ``trace_id``, takes
# five times as long whatever it joins, 25 microseconds a row.
_LIVE_COLUMNS = LIVE_USAGE_COLUMNS
for _stored, _name in {
    **_PROOF_ATTRIBUTES,
    "ifNull(parent_span_id, '') AS parent": "parents.parent AS parent",
    "trace_id,": "chosen.trace AS trace,",
    "span_id,": "chosen.span AS span,",
}.items():
    if _stored not in _LIVE_COLUMNS:
        raise RuntimeError("why_decompose.USAGE_COLUMNS has other parts than it had")
    _LIVE_COLUMNS = _LIVE_COLUMNS.replace(_stored, _name)

_USES_PROOF = (
    "(chosen.cost_usd != 0 OR chosen.input_tokens > 0 "
    "OR chosen.output_tokens > 0 OR chosen.cost_unknown = 1)"
)
_SLIM_LIVE_COLUMNS = f"""chosen.trace AS trace, chosen.span AS span, parents.parent AS parent,
            if(chosen.kind = 'LLM', 1, 0) AS is_llm, toFloat64(chosen.cost_usd) AS cost,
            chosen.input_tokens AS input_tokens, chosen.output_tokens AS output_tokens,
            if(chosen.kind = 'LLM' OR NOT {_USES_PROOF}, 0,
                multiIf(chosen.name = '{SUMMARY_NAME}', 1,
                    ifNull(toString(chosen.raw_contribution), '') = 'none', 0,
                    ifNull(toString(chosen.raw_operation), '') = 'invoke_agent', 2, 0))
                AS wrapper"""


# Whether a span counts, needs a price and has one. A missing attribute is NULL,
# so each test names NULL itself: ``ifNull`` would leave the fast path.
_ADDS = "(attributes['fi.usage.contribution'] IS NULL OR attributes['fi.usage.contribution'] != 'none')"
_BILLABLE = "(kind = 'LLM' OR input_tokens > 0 OR output_tokens > 0 OR attributes['fi.usage.scope'] = 'turn')"
_HAS_PRICE = "(cost_usd != 0 OR attributes['fi.cost.kind'] IN ('provider_reported', 'estimated'))"
_NO_PRICE = "attributes['cost_unknown'] = 1"
PRICED_SQL = f"{_ADDS} AND (attributes['cost_unknown'] IS NULL OR attributes['cost_unknown'] = 0) AND ({_BILLABLE} OR {_HAS_PRICE})"


# An agent span with usage that may repeat what the spans under it used.
_WRAPPER = (
    f"kind != 'LLM' AND {_ADDS} AND (name = '{SUMMARY_NAME}' "
    "OR attributes['gen_ai.operation.name'] = 'invoke_agent')"
)
_SPENT = "(cost_usd != 0 OR input_tokens > 0 OR output_tokens > 0)"


# The proof of ``usage_ctes`` alone. A CTE is read again wherever it is named, and
# each time that is a whole pass over ``live``: which traces to prove is known
# here from the sums, and nobody asks for the totals of those traces.
_, _, _PROOF = usage_ctes().partition("repeats AS (")
_PROOF, _, _totals = _PROOF.rpartition("), trace_usage AS (")
if not _PROOF or "live" not in _totals:
    raise RuntimeError("why_decompose.usage_ctes has other parts than it had")
# ``live`` is of the traces to prove alone here, so it is not joined with them.
_PROOF = _PROOF.replace("INNER JOIN wrapped ON wrapped.wrapped_trace = live.trace_id", "")
_PROOF = _PROOF.replace("trace_id", "trace").replace("span_id", "span")


def repeating_ctes(scope: str) -> str:
    """CTEs that end in ``repeating``: the spans (``repeat_trace``,
    ``repeat_span``) of ``scope`` that repeat the usage of the spans under them.

    The proof (``usage_ctes``) needs the parents, and those are only read with
    every span whole. Sums settle most traces without them, by the rule of
    ``trace_usage.trace_totals_sql``: agent spans that each used what all model
    calls of the trace used together repeat them, and one that used more than
    all other spans together repeats nothing. Remaining traces use parent links
    from ``span_search_index`` (falling back to ``spans`` only for spans absent
    from the index) with an exact 1/2-hop ancestor-sum equi-join for shallow
    ``invoke_agent`` traces and the full recursive ``_PROOF`` for deeper trees,
    cycles, ``pydantic_ai.agent.run`` wrappers, or unpriced wrappers.
    """
    edges = ("low", "high")
    same = " AND ".join(
        f"w.{edge}_{part} = bt.c_{part}" for edge in edges for part in ("input", "output")
    )
    near = " AND ".join(
        f"abs(w.{edge}_cost - bt.c_cost) <= greatest(abs(bt.c_cost) * 1e-9, 1e-18)"
        for edge in edges
    )
    between = "FROM judged WHERE verdict = 'some'"
    in_scope = f"(SELECT count() FROM spans WHERE {scope})"  # noqa: S608
    idx_scope = _START_NS_BOUND_RE.sub("", scope)

    def either(columns: str, relation: str, ids: str, few: str, when: str = "") -> str:
        read = f"SELECT {columns} FROM spans WHERE {when}{scope}"  # noqa: S608
        return f"""{read}
                AND start_ns >= (SELECT if(count() = 0 OR NOT ({few}),
                    {_NEVER_NS}, min(first_ns)) {relation})
                AND span_id IN ({ids})
            UNION ALL {read}
                AND start_ns >= (SELECT if(count() = 0 OR {few},
                    {_NEVER_NS}, min(first_ns)) {relation})
                AND start_ns <= (SELECT if(count() = 0, 0, max(last_ns)) {relation})"""

    # A parent is a column of ``span_search_index``. Only of a span that is not
    # there is it read in ``spans`` (never with ``trace_id IN`` beside
    # ``parent_span_id``, which walks the set for every span).
    unlisted = either(
        "trace_id AS of_trace, span_id AS of_span, ifNull(parent_span_id, '') AS parent",
        "FROM unlisted",
        "SELECT span FROM unlisted",
        f"{_BY_ID_SHARE} * count() <= {in_scope}",
        # The server leaves out a read whose first test has no column in it.
        "(SELECT count() FROM unlisted) > 0 AND ",
    )
    return f"""agent_spans AS (
        SELECT trace_id AS t, span_id AS s, name, input_tokens, output_tokens, cost_usd
        FROM spans WHERE {scope} AND {_WRAPPER}
    ), of_agents AS (
        SELECT t, min(input_tokens) AS low_input, max(input_tokens) AS high_input,
            min(output_tokens) AS low_output, max(output_tokens) AS high_output,
            min(cost_usd) AS low_cost, max(cost_usd) AS high_cost
        FROM agent_spans WHERE {_SPENT} GROUP BY t
    ), judged AS (
        SELECT w.t AS t, bt.first_ns AS first_ns,
            multiIf(ifNull({same} AND {near}, false), 'all',
                2 * w.low_input > bt.input OR 2 * w.low_output > bt.output,
                'none', 'some') AS verdict
        FROM of_agents AS w
        INNER JOIN (
            SELECT trace_id AS t, sum(input_tokens) AS input, sum(output_tokens) AS output,
                min(start_ns) AS first_ns,
                sumIf(input_tokens, kind = 'LLM') AS c_input,
                sumIf(output_tokens, kind = 'LLM') AS c_output,
                sumIf(cost_usd, kind = 'LLM') AS c_cost
            FROM spans
            WHERE {scope}
              AND start_ns >= (SELECT if(count() = 0, {_NEVER_NS}, 0) FROM of_agents)
              AND trace_id IN (SELECT t FROM of_agents)
            GROUP BY t
        ) AS bt ON bt.t = w.t
    ), wrapped AS (
        SELECT t AS wrapped_trace {between}
    ), chosen AS (
        SELECT trace_id AS trace, span_id AS span, start_ns, kind, cost_usd,
            input_tokens, output_tokens
        FROM spans
        WHERE {scope}
          AND start_ns >= (SELECT if(count() = 0, {_NEVER_NS}, min(first_ns)) {between})
          AND trace_id IN (SELECT wrapped_trace FROM wrapped)
    ), listed_parents AS (
        -- ZoneMap start_ns guard prunes 100% of .ctseg segments when ``wrapped``
        -- is empty (note: a bare ``(SELECT count() FROM wrapped) > 0`` folds to
        -- ``false`` on custom tables in v1.14.2 and disables .ctseg pushdown).
        SELECT trace_id AS of_trace, span_id AS of_span, parent_span_id AS parent
        FROM {SEARCH_INDEX_TABLE}
        WHERE start_ns >= (SELECT if(count() = 0, {_NEVER_NS}, 0) FROM wrapped)
          AND {idx_scope} AND trace_id IN (SELECT wrapped_trace FROM wrapped)
    ), unlisted AS (
        SELECT chosen.trace AS trace, chosen.span AS span, chosen.start_ns AS first_ns,
            chosen.start_ns AS last_ns
        FROM chosen LEFT ANTI JOIN listed_parents ON listed_parents.of_trace = chosen.trace
            AND listed_parents.of_span = chosen.span
    ), parents AS (
        SELECT of_trace, of_span, parent FROM listed_parents
        UNION ALL
        SELECT late.of_trace AS of_trace, late.of_span AS of_span, late.parent AS parent FROM (
            {unlisted}
        ) AS late INNER JOIN unlisted ON unlisted.trace = late.of_trace AND unlisted.span = late.of_span
    ), p_links AS (
        SELECT of_trace AS trace, of_span AS span, parent FROM parents
        WHERE parent != '' AND of_span IN (SELECT parent FROM parents WHERE parent != '')
    ), deep_traces AS (
        SELECT trace FROM (
            SELECT a.trace AS trace
            FROM p_links AS a INNER JOIN p_links AS b
                ON b.trace = a.trace AND b.span = a.parent
            WHERE b.parent != ''
            UNION ALL
            SELECT t AS trace FROM agent_spans
            WHERE name = '{SUMMARY_NAME}' AND t IN (SELECT wrapped_trace FROM wrapped)
            UNION ALL
            SELECT trace_id AS trace FROM spans
            WHERE (SELECT count() FROM wrapped) > 0
              AND {scope} AND {_WRAPPER} AND {_NO_PRICE}
              AND trace_id IN (SELECT wrapped_trace FROM wrapped)
        ) AS dt GROUP BY trace
    ), live AS (
        SELECT {_SLIM_LIVE_COLUMNS}
        FROM (
            SELECT trace_id AS trace, span_id AS span, name, kind, cost_usd,
                input_tokens, output_tokens, attributes['cost_unknown'] AS cost_unknown,
                attributes['fi.usage.contribution'] AS raw_contribution,
                attributes['gen_ai.operation.name'] AS raw_operation
            FROM spans
            WHERE (SELECT count() FROM deep_traces) > 0 AND {scope}
              AND trace_id IN (SELECT trace FROM deep_traces)
        ) AS chosen
        INNER JOIN parents ON parents.of_trace = chosen.trace AND parents.of_span = chosen.span
    ), deep_repeats AS ({_PROOF}), llm_nodes AS (
        SELECT c.trace AS trace, c.span AS span, p.parent AS parent, ifNull(gp.parent, '') AS gp,
            c.input_tokens AS input_tokens, c.output_tokens AS output_tokens,
            toFloat64(c.cost_usd) AS cost
        FROM (SELECT trace, span, input_tokens, output_tokens, cost_usd FROM chosen WHERE kind = 'LLM') AS c
        INNER JOIN parents AS p ON p.of_trace = c.trace AND p.of_span = c.span
        LEFT JOIN p_links AS gp ON gp.trace = c.trace AND gp.span = p.parent
        WHERE p.parent != '' AND p.parent != c.span
    ), shallow_repeats AS (
        SELECT w.t AS repeat_trace, w.s AS repeat_span
        FROM (
            SELECT t, s, toFloat64(cost_usd) AS cost, input_tokens, output_tokens
            FROM agent_spans
            WHERE {_SPENT} AND t IN (SELECT wrapped_trace FROM wrapped)
              AND t NOT IN (SELECT trace FROM deep_traces)
        ) AS w
        INNER JOIN (
            SELECT trace, ancestor, sum(input_tokens) AS in_tok,
                sum(output_tokens) AS out_tok, sum(cost) AS sum_cost
            FROM (
                SELECT trace, parent AS ancestor, input_tokens, output_tokens, cost FROM llm_nodes
                UNION ALL
                SELECT trace, gp AS ancestor, input_tokens, output_tokens, cost
                FROM llm_nodes WHERE gp != '' AND gp != span
            ) AS edges GROUP BY trace, ancestor
        ) AS a ON a.trace = w.t AND a.ancestor = w.s
        WHERE w.input_tokens = a.in_tok AND w.output_tokens = a.out_tok
          AND abs(w.cost - a.sum_cost) <= greatest(abs(w.cost) * 1e-9, 1e-18)
    ), repeating AS (
        SELECT t AS repeat_trace, s AS repeat_span FROM agent_spans
        WHERE {_SPENT} AND t IN (SELECT t FROM judged WHERE verdict = 'all')
        UNION ALL SELECT repeat_trace, repeat_span FROM shallow_repeats
        UNION ALL SELECT repeat_trace, repeat_span FROM deep_repeats
    )"""  # noqa: S608 - fragments built in code; values are bound


def user_usage_ctes(scope: str, owned: str, matching: str, bucket: str) -> str:
    """CTEs that end in ``used``: what each user did and used, by session, trace
    and ``bucket``, over the spans in ``scope`` that are ``owned`` by the users
    asked for and that ``matching`` selects. Every column adds up.

    An agent span that repeats the usage of the spans under it comes back once
    more in ``used``, as a row that takes its usage away. The proof
    (``repeating_ctes``) is over whole traces, also over spans that are another
    user's or that do not match.
    """
    where = f"{scope} AND {owned} AND ({matching})"
    return f"""facts AS (
        SELECT user_id AS owner, session_id AS session, trace_id AS trace, {bucket} AS bucket,
            count() AS spans_count, min(start_ns) AS first_ns, max(start_ns) AS last_start_ns,
            max(end_ns) AS last_end_ns, sumIf(cost_usd, {_ADDS}) AS cost,
            sumIf(input_tokens, {_ADDS}) AS input_tokens,
            sumIf(output_tokens, {_ADDS}) AS output_tokens,
            countIf({PRICED_SQL}) AS priced, countIf({_ADDS} AND {_NO_PRICE} AND {_BILLABLE}) AS unpriced,
            sum(duration_ms) AS latency_ms, countIf(kind = 'LLM') AS calls, countIf(kind = 'GUARDRAIL') AS guards,
            countIf(status = 'ERROR') AS errors
        FROM spans WHERE {where} GROUP BY owner, session, trace, bucket
    ), {repeating_ctes(scope)}, unpriced_wrappers AS (
        SELECT trace_id AS t, span_id AS s FROM spans
        WHERE (SELECT count() FROM repeating) > 0 AND {where} AND {_WRAPPER} AND {_NO_PRICE}
          AND trace_id IN (SELECT repeat_trace FROM repeating)
    ), wrappers AS (
        SELECT user_id, session_id, trace_id AS trace, span_id AS span, start_ns, cost_usd,
            input_tokens, output_tokens
        FROM spans
        WHERE (SELECT count() FROM repeating) > 0 AND {where} AND {_WRAPPER}
          AND trace_id IN (SELECT repeat_trace FROM repeating)
    ), used AS (
        SELECT * FROM facts
        UNION ALL
        SELECT again.user_id AS owner, again.session_id AS session, again.trace AS trace,
            {bucket.replace("start_ns", "again.start_ns")} AS bucket, 0 AS spans_count,
            again.start_ns AS first_ns, again.start_ns AS last_start_ns,
            again.start_ns AS last_end_ns, -again.cost_usd AS cost,
            -again.input_tokens AS input_tokens, -again.output_tokens AS output_tokens,
            if(uw.s IS NOT NULL, 0, -1) AS priced,
            if(uw.s IS NOT NULL AND again.input_tokens + again.output_tokens > 0, -1, 0) AS unpriced,
            0 AS latency_ms, 0 AS calls, 0 AS guards, 0 AS errors
        FROM wrappers AS again INNER JOIN (
            SELECT repeat_trace, repeat_span FROM repeating GROUP BY repeat_trace, repeat_span
        ) AS proven ON proven.repeat_trace = again.trace AND proven.repeat_span = again.span
        LEFT JOIN unpriced_wrappers AS uw ON uw.t = again.trace AND uw.s = again.span
    )"""  # noqa: S608 - fragments built in code; values are bound


def one_user_sql(ids: str, project: str) -> str:
    """The spans of the live user of the project that has one of ``ids``, a
    bound array. ``organization_id`` is bound too. No such user, no spans."""
    every = every_id_sql(USER_REMAP, ids)
    return f"""{has_id_sql("user_id")} AND user_id IN {every} AND (
            SELECT count() FROM curated_end_users
            WHERE {project} AND org_id IN ({{organization_id:String}}, '')
                AND end_user_id IN {every}) > 0"""  # noqa: S608 - fixed SQL


__all__ = ["PRICED_SQL", "one_user_sql", "repeating_ctes", "user_usage_ctes"]
