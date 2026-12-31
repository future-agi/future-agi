"""The spans of chosen users, and which of their usage counts."""

from __future__ import annotations

from .merged_ids import USER_REMAP, every_id_sql, has_id_sql
from .trace_usage import LIVE_USAGE_COLUMNS
from .why_decompose import SUMMARY_NAME, usage_ctes

_NEVER_NS = 9_000_000_000_000_000_000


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


def repeating_ctes(scope: str) -> str:
    """CTEs that end in ``repeating``: the spans (``repeat_trace``,
    ``repeat_span``) of ``scope`` that repeat the usage of the spans under them.

    The proof (``usage_ctes``) needs the parents, and those are only read with
    every span whole. Sums settle most traces without them, by the rule of
    ``trace_usage.trace_totals_sql``: agent spans that each used what all model
    calls of the trace used together repeat them, and one that used more than
    all other spans together repeats nothing. The proof is of the traces
    between, over the time they cover.
    """
    edges = ("low", "high")
    same = " AND ".join(f"w.{edge}_{part} = calls.{part}" for edge in edges for part in ("input", "output"))
    near = " AND ".join(
        f"abs(w.{edge}_cost - calls.cost) <= greatest(abs(calls.cost) * 1e-9, 1e-18)" for edge in edges
    )
    between = "FROM judged WHERE verdict = 'some'"
    # Without such a span there is nothing to compare, and nothing is read.
    any_agent = f"start_ns >= (SELECT if(count() = 0, {_NEVER_NS}, 0) FROM of_agents)"
    return f"""of_agents AS (
        SELECT trace_id AS t, min(input_tokens) AS low_input, max(input_tokens) AS high_input,
            min(output_tokens) AS low_output, max(output_tokens) AS high_output,
            min(cost_usd) AS low_cost, max(cost_usd) AS high_cost
        FROM spans WHERE {scope} AND {_WRAPPER} AND {_SPENT} GROUP BY t
    ), whole AS (
        SELECT trace_id AS t, sum(input_tokens) AS input, sum(output_tokens) AS output,
            min(start_ns) AS first_ns, max(start_ns) AS last_ns
        FROM spans WHERE {scope} AND {any_agent} GROUP BY t
    ), calls AS (
        SELECT trace_id AS t, sum(input_tokens) AS input, sum(output_tokens) AS output,
            sum(cost_usd) AS cost
        FROM spans WHERE {scope} AND {any_agent} AND kind = 'LLM' GROUP BY t
    ), judged AS (
        SELECT w.t AS t, whole.first_ns AS first_ns, whole.last_ns AS last_ns,
            multiIf(ifNull({same} AND {near}, false), 'all',
                2 * w.low_input > whole.input OR 2 * w.low_output > whole.output,
                'none', 'some') AS verdict
        FROM of_agents AS w INNER JOIN whole ON whole.t = w.t LEFT JOIN calls ON calls.t = w.t
    ), live AS (
        SELECT {LIVE_USAGE_COLUMNS} FROM spans WHERE {scope}
            AND start_ns >= (SELECT if(count() = 0, {_NEVER_NS}, min(first_ns)) {between})
            AND start_ns <= (SELECT if(count() = 0, 0, max(last_ns)) {between})
            AND trace_id IN (SELECT t {between})
    ), wrapped AS (
        SELECT t AS wrapped_trace {between}
    ), repeats AS ({_PROOF}), repeating AS (
        SELECT listed.t AS repeat_trace, listed.s AS repeat_span FROM (
            SELECT trace_id AS t, span_id AS s FROM spans WHERE {scope} AND {_WRAPPER} AND {_SPENT}
        ) AS listed SEMI LEFT JOIN (
            SELECT t FROM judged WHERE verdict = 'all'
        ) AS settled ON settled.t = listed.t
        UNION ALL SELECT repeat_trace, repeat_span FROM repeats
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
        SELECT user_id AS owner, session_id AS session, trace_id, {bucket} AS bucket,
            count() AS spans_count, min(start_ns) AS first_ns, max(start_ns) AS last_start_ns,
            max(end_ns) AS last_end_ns, sumIf(cost_usd, {_ADDS}) AS cost,
            sumIf(input_tokens, {_ADDS}) AS input_tokens,
            sumIf(output_tokens, {_ADDS}) AS output_tokens,
            countIf({PRICED_SQL}) AS priced, countIf({_ADDS} AND {_NO_PRICE} AND {_BILLABLE}) AS unpriced,
            sum(duration_ms) AS latency_ms, countIf(kind = 'LLM') AS calls, countIf(kind = 'GUARDRAIL') AS guards,
            countIf(status = 'ERROR') AS errors
        FROM spans WHERE {where} GROUP BY owner, session, trace_id, bucket
    ), wrappers AS (
        SELECT user_id, session_id, trace_id, span_id, start_ns, cost_usd, input_tokens,
            output_tokens, attributes['cost_unknown'] AS no_price
        FROM spans WHERE {where} AND {_WRAPPER}
    ), {repeating_ctes(scope)}, used AS (
        SELECT * FROM facts
        UNION ALL
        SELECT again.user_id AS owner, again.session_id AS session, again.trace_id AS trace_id,
            {bucket.replace("start_ns", "again.start_ns")} AS bucket, 0 AS spans_count,
            again.start_ns AS first_ns, again.start_ns AS last_start_ns,
            again.start_ns AS last_end_ns, -again.cost_usd AS cost,
            -again.input_tokens AS input_tokens, -again.output_tokens AS output_tokens,
            if(ifNull(again.no_price, 0) = 1, 0, -1) AS priced,
            if(ifNull(again.no_price, 0) = 1 AND again.input_tokens + again.output_tokens > 0, -1, 0) AS unpriced,
            0 AS latency_ms, 0 AS calls, 0 AS guards, 0 AS errors
        FROM wrappers AS again INNER JOIN (
            SELECT repeat_trace, repeat_span FROM repeating GROUP BY repeat_trace, repeat_span
        ) AS proven ON proven.repeat_trace = again.trace_id AND proven.repeat_span = again.span_id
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
