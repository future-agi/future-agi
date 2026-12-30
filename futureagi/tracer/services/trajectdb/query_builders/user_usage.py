"""The spans of chosen users, and which of their usage counts."""

from __future__ import annotations

from .merged_ids import USER_REMAP, every_id_sql, has_id_sql
from .trace_usage import LIVE_USAGE_COLUMNS
from .why_decompose import SUMMARY_NAME, usage_ctes


# Whether a span counts, needs a price and has one. A missing attribute is NULL,
# so each test names NULL itself: ``ifNull`` would leave the fast path.
_ADDS = "(attributes['fi.usage.contribution'] IS NULL OR attributes['fi.usage.contribution'] != 'none')"
_BILLABLE = "(kind = 'LLM' OR input_tokens > 0 OR output_tokens > 0 OR attributes['fi.usage.scope'] = 'turn')"
_HAS_PRICE = "(cost_usd != 0 OR attributes['fi.cost.kind'] IN ('provider_reported', 'estimated'))"
_NO_PRICE = "attributes['cost_unknown'] = 1"
PRICED_SQL = f"{_ADDS} AND (attributes['cost_unknown'] IS NULL OR attributes['cost_unknown'] = 0) AND ({_BILLABLE} OR {_HAS_PRICE})"


def user_usage_ctes(scope: str, owned: str, matching: str, bucket: str) -> str:
    """CTEs that end in ``used``: what each user did and used, by session, trace
    and ``bucket``, over the spans in ``scope`` that are ``owned`` by the users
    asked for and that ``matching`` selects. Every column adds up.

    An agent span that repeats the usage of the spans under it comes back once
    more in ``used``, as a row that takes its usage away. The proof
    (``usage_ctes``) needs the parent of every span of the trace, also of those
    that are another user's or that do not match. Reading parents is slow, so
    only the traces with a span that can repeat are read: a join from none of
    them reads nothing.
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
        FROM spans WHERE {where} AND kind != 'LLM' AND {_ADDS}
            AND (name = '{SUMMARY_NAME}' OR attributes['gen_ai.operation.name'] = 'invoke_agent')
    ), can_repeat AS (
        SELECT trace_id AS repeat_id FROM wrappers GROUP BY repeat_id
    ), live AS (
        SELECT {LIVE_USAGE_COLUMNS}
        FROM can_repeat INNER JOIN spans ON trace_id = repeat_id
        WHERE {scope}
    ), {usage_ctes()}, used AS (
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
            SELECT repeat_trace, repeat_span FROM repeats GROUP BY repeat_trace, repeat_span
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


__all__ = ["PRICED_SQL", "one_user_sql", "user_usage_ctes"]
