"""The end users of a project, with what each of them did and used.

A user is a live row of ``curated_end_users``, so a deleted one, or one of
another organization, is not listed, and spans without a user belong to nobody.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from .base import (
    SPAN_TABLE,
    USER_TABLE,
    BaseQueryBuilder,
    _column_id,
    _filter_config,
    _operator,
)
from .evals import EVAL_TABLE, evals_of_configs_sql, id_list
from .filters import (
    ROOT_MARK_SQL,
    TrajectDbFilterCompiler,
    UnknownFilterColumnError,
    normalize_filter_op,
    span_filters,
    unmarked_sql,
)
from .merged_ids import (
    NIL_ID,
    SESSION_REMAP,
    USER_REMAP,
    every_id_sql,
    has_id_sql,
    stored_id,
    survivor_map_sql,
)
from .user_usage import (
    _ADDS,
    _BILLABLE,
    _NO_PRICE,
    _WRAPPER,
    PRICED_SQL,
    one_user_sql,
    repeating_ctes,
)

_TIMES = frozenset({"activated_at", "last_active"})
_COUNTS = ("num_active_days", "num_llm_calls", "num_guardrails_triggered", "num_traces_with_errors", "num_sessions", "num_traces", "total_tokens", "input_tokens", "output_tokens")


def _iso(epoch_ns: Any) -> str | None:
    if epoch_ns is None:
        return None
    seconds, rest = divmod(int(epoch_ns), 1_000_000_000)
    return datetime.fromtimestamp(seconds, UTC).replace(microsecond=rest // 1000).isoformat()


class UserListQueryBuilder(BaseQueryBuilder):
    TABLE = SPAN_TABLE
    # A filter or sort column -> the column of a row it means.
    OUTPUT_FILTER_MAP = {
        "user_id": "user_id", "user_id_type": "user_id_type", "user_id_hash": "user_id_hash",
        "activated_at": "activated_at", "created_at": "activated_at", "last_active": "last_active",
        "num_active_days": "num_active_days", "active_days": "num_active_days",
        "total_cost": "total_cost", "cost": "total_cost", "avg_cost": "total_cost",
        "total_tokens": "total_tokens", "tokens": "total_tokens",
        "input_tokens": "input_tokens", "prompt_tokens": "input_tokens",
        "output_tokens": "output_tokens", "completion_tokens": "output_tokens",
        "num_traces": "num_traces", "traffic": "num_traces", "num_sessions": "num_sessions",
        "avg_session_duration": "avg_session_duration",
        "avg_trace_latency": "avg_trace_latency", "avg_latency": "avg_trace_latency",
        "latency": "avg_trace_latency", "latency_ms": "avg_trace_latency",
        "num_llm_calls": "num_llm_calls",
        "num_guardrails_triggered": "num_guardrails_triggered",
        "num_traces_with_errors": "num_traces_with_errors", "project_id": "project_id",
    }

    def __init__(self, *args: Any, organization_id: str | None = None, workspace_id: str | None = None, include_null_workspace: bool = False, end_user_id: str | None = None, search: str | None = None, eval_config_ids: list[str] | None = None, annotation_label_ids: list[str] | None = None, **kwargs: Any) -> None:
        """``end_user_id`` keeps the list to one user, by any of the user's ids,
        and needs ``organization_id``. A workspace is chosen by its projects, so
        ``workspace_id`` and ``include_null_workspace`` change nothing."""
        super().__init__(*args, **kwargs)
        if end_user_id is not None and not organization_id:
            raise ValueError("one user is read within an organization")
        self.organization_id = str(organization_id) if organization_id else None
        self.workspace_id = workspace_id
        self.end_user_id = stored_id(end_user_id) if end_user_id is not None else None
        self.search = search.strip() if search else None
        self.eval_config_ids = tuple(eval_config_ids or ())
        self.annotation_label_ids = tuple(annotation_label_ids or ())

    @classmethod
    def _is_output_filter(cls, item: dict[str, Any]) -> bool:
        source = str(_filter_config(item).get("col_type") or _filter_config(item).get("colType") or "").upper()
        return source not in {"SPAN_ATTRIBUTE", "EVAL_METRIC", "ANNOTATION", "SKILL"} and not cls.is_datetime_filter(item) and _column_id(item) in cls.OUTPUT_FILTER_MAP

    def _owned(self, params: dict[str, Any]) -> str:
        if self.end_user_id is None:
            return has_id_sql("user_id")
        params["end_user_ids"] = [self.end_user_id]
        return one_user_sql("{end_user_ids:Array(String)}", self.project_predicate())

    def _row_conditions(self, params: dict[str, Any]) -> str:
        """The filters on a user's own row, by its columns."""
        compiler = TrajectDbFilterCompiler(alias="")
        conditions = []
        for item in filter(self._is_output_filter, self.filters):
            column = self.OUTPUT_FILTER_MAP[_column_id(item)]
            op = normalize_filter_op(_operator(item)) or "equals"
            value = _filter_config(item).get("filter_value", _filter_config(item).get("filterValue"))
            compiled = compiler._compile_time(column, op, value) if column in _TIMES else compiler._compare(column, op, value, f"row_{column}")
            conditions.append(f"({compiled})")
        params.update(compiler.params)
        if self.search:
            params["search"] = self.search
            conditions.append("positionCaseInsensitive(user_id, {search:String}) > 0")
        return " AND ".join(conditions) or "1 = 1"

    def _order(self) -> str:
        parts = []
        for item in self.sort_params:
            column = self.OUTPUT_FILTER_MAP.get(_column_id(item))
            if column is None:
                raise UnknownFilterColumnError(f"unsupported sort column {_column_id(item)!r}")
            direction = str(item.get("direction") or item.get("order") or "desc").upper()
            parts.append(f"{column} {'ASC' if direction.startswith('ASC') else 'DESC'} NULLS LAST")
        return ", ".join([*(parts or ["last_active DESC"]), "end_user_id DESC"])

    def _early_columns(self, *, include_sort: bool) -> set[str]:
        """Output columns referenced before pagination (filters, and sorts when paging)."""
        cols = {
            self.OUTPUT_FILTER_MAP[_column_id(item)]
            for item in filter(self._is_output_filter, self.filters)
        }
        if include_sort:
            for item in self.sort_params:
                column = self.OUTPUT_FILTER_MAP.get(_column_id(item))
                if column is not None:
                    cols.add(column)
        return cols

    def _users(
        self,
        params: dict[str, Any],
        *,
        early_day: bool = True,
        early_session: bool = True,
        early_latency: bool = True,
    ) -> tuple[str, str]:
        """``(WITH ... CTEs ending in page_base, listed_predicate)``.

        Core per-user totals aggregate directly on ``spans`` by ``user_id`` on the
        columnar path; repeating wrapper usage is deducted per user, and merged
        users (``end_user_id_remap``) run on their own guarded path. Active days,
        session durations, and trace latency are computed across all users only
        when an output filter or sort requires them; otherwise they are deferred
        to the paginated page.
        """
        if self.organization_id:
            params["organization_id"] = self.organization_id
        project = self.project_predicate()
        of_organization = " AND org_id IN ({organization_id:String}, '')" if self.organization_id else ""
        spans = [item for item in self.filters if not self._is_output_filter(item)]
        scope, owned, matching = self.span_scope(params), self._owned(params), span_filters(spans, params)
        listed = f"{scope} AND {owned} AND ({matching})"
        users_map, sessions_map = (survivor_map_sql(table, project) for table in (USER_REMAP, SESSION_REMAP))

        extra_ctes: list[str] = []
        merged_selects: list[str] = []
        merged_joins: list[str] = []
        core_selects: list[str] = []
        core_joins: list[str] = []
        base_selects: list[str] = []

        if early_day:
            extra_ctes.append(f"""by_day AS (
                SELECT owner AS k, count() AS num_active_days
                FROM (
                    SELECT user_id AS owner, toStartOfDay(start_ns) AS bucket
                    FROM spans WHERE {listed} GROUP BY owner, bucket
                ) AS ud GROUP BY k
            )""")
            merged_selects.append("m_d.num_active_days AS num_active_days")
            merged_joins.append("""LEFT JOIN (
                SELECT umap.survivor AS k, uniqExact(f.bucket) AS num_active_days
                FROM merged_facts AS f INNER JOIN umap ON umap.any_id = f.owner GROUP BY k
            ) AS m_d ON m_d.k = m_u.k""")
            core_selects.append("bd.num_active_days AS num_active_days")
            core_joins.append("LEFT JOIN by_day AS bd ON bd.k = u.k")
            base_selects.append("u.num_active_days AS num_active_days")

        if early_session:
            extra_ctes.append(f"""by_session AS (
                SELECT owner AS k, count() AS num_sessions,
                    avg((greatest(ifNull(last_end_ns, last_start_ns), last_start_ns) - first_ns) / 1000000000.0) AS avg_session_duration
                FROM (
                    SELECT user_id AS owner, session_id AS sid, min(start_ns) AS first_ns,
                        max(start_ns) AS last_start_ns, max(end_ns) AS last_end_ns
                    FROM spans WHERE {listed} AND session_id != '' AND session_id != '{NIL_ID}'
                    GROUP BY owner, sid
                ) AS us GROUP BY k
            ), smap_sessions AS (
                SELECT owner AS k, count() AS num_sessions, avg(seconds) AS avg_session_duration FROM (
                    SELECT us.owner AS owner, ifNull(smap.survivor, us.sid) AS sid,
                        (max(greatest(ifNull(us.last_end_ns, us.last_start_ns), us.last_start_ns)) - min(us.first_ns)) / 1000000000.0 AS seconds
                    FROM (
                        SELECT user_id AS owner, session_id AS sid, min(start_ns) AS first_ns,
                            max(start_ns) AS last_start_ns, max(end_ns) AS last_end_ns
                        FROM spans
                        WHERE (SELECT count() FROM smap) > 0 AND {listed}
                          AND session_id != '' AND session_id != '{NIL_ID}'
                          AND user_id IN (
                              SELECT user_id FROM spans
                              WHERE (SELECT count() FROM smap) > 0 AND {listed}
                                AND session_id IN (SELECT any_id FROM smap) GROUP BY user_id
                          )
                        GROUP BY owner, sid
                    ) AS us LEFT JOIN smap ON smap.any_id = us.sid
                    GROUP BY owner, sid
                ) AS ms GROUP BY owner
            )""")
            merged_selects.append(
                "ifNull(m_s.num_sessions, 0) AS num_sessions, "
                "ifNull(m_s.avg_session_duration, 0) AS avg_session_duration"
            )
            merged_joins.append(f"""LEFT JOIN (
                SELECT k, count() AS num_sessions, avg(seconds) AS avg_session_duration FROM (
                    SELECT umap.survivor AS k, ifNull(smap.survivor, f.session) AS sid,
                        (max(greatest(ifNull(f.last_end_ns, f.last_start_ns), f.last_start_ns)) - min(f.first_ns)) / 1000000000.0 AS seconds
                    FROM merged_facts AS f INNER JOIN umap ON umap.any_id = f.owner
                    LEFT JOIN smap ON smap.any_id = f.session
                    WHERE f.session != '' AND f.session != '{NIL_ID}' GROUP BY k, sid
                ) AS mss GROUP BY k
            ) AS m_s ON m_s.k = m_u.k""")
            core_selects.append(
                "ifNull(ss.num_sessions, ifNull(bs.num_sessions, 0)) AS num_sessions, "
                "ifNull(ss.avg_session_duration, ifNull(bs.avg_session_duration, 0)) AS avg_session_duration"
            )
            core_joins.append(
                "LEFT JOIN by_session AS bs ON bs.k = u.k "
                "LEFT JOIN smap_sessions AS ss ON ss.k = u.k"
            )
            base_selects.append(
                "u.num_sessions AS num_sessions, "
                "round(u.avg_session_duration, 2) AS avg_session_duration"
            )

        if early_latency:
            extra_ctes.append(f"""roots AS (
                SELECT user_id AS owner, trace_id AS trace, min(start_ns) AS began,
                    sum(duration_ms) AS sum_took, count() AS n
                FROM spans WHERE {listed} AND {ROOT_MARK_SQL} = '1' GROUP BY owner, trace
            ), others AS (
                SELECT owner, trace, min(began) AS began FROM (
                    SELECT user_id AS owner, trace_id AS trace, min(start_ns) AS began
                    FROM spans WHERE {listed} AND {ROOT_MARK_SQL} != '1'
                    GROUP BY owner, trace
                    UNION ALL
                    SELECT user_id AS owner, trace_id AS trace, min(start_ns) AS began
                    FROM spans WHERE {listed} AND {unmarked_sql(ROOT_MARK_SQL, scope)}
                    GROUP BY owner, trace
                ) AS non_roots GROUP BY owner, trace
            ), bad_traces AS (
                SELECT o.owner AS owner, o.trace AS trace,
                    if(r.n IS NULL, o.began, least(o.began, r.began)) AS began,
                    ifNull(r.sum_took, 0) AS drop_took, ifNull(r.n, 0) AS drop_cnt
                FROM others AS o
                LEFT JOIN roots AS r ON r.trace = o.trace AND r.owner = o.owner
                WHERE r.n IS NULL OR r.n > 1 OR o.began <= r.began
                UNION ALL
                SELECT r.owner AS owner, r.trace AS trace, r.began AS began,
                    r.sum_took AS drop_took, r.n AS drop_cnt
                FROM (SELECT * FROM roots WHERE n > 1) AS r
                LEFT ANTI JOIN others AS o ON o.trace = r.trace AND o.owner = r.owner
            ), by_latency AS (
                SELECT owner AS k, sum(sum_took) / nullIf(sum(cnt), 0) AS avg_trace_latency
                FROM (
                    SELECT user_id AS owner, sum(duration_ms) AS sum_took, count() AS cnt
                    FROM spans WHERE {listed} AND {ROOT_MARK_SQL} = '1' GROUP BY owner
                    UNION ALL
                    SELECT owner, -sum(drop_took) AS sum_took, -sum(drop_cnt) AS cnt
                    FROM bad_traces WHERE drop_cnt > 0 GROUP BY owner
                    UNION ALL
                    SELECT t.owner AS owner, sum(t.took) AS sum_took, count() AS cnt FROM (
                        SELECT raw.owner AS owner, raw.trace AS trace, max(raw.duration_ms) AS took
                        FROM (
                            SELECT user_id AS owner, trace_id AS trace, start_ns, duration_ms
                            FROM spans WHERE (SELECT count() FROM bad_traces) > 0 AND {listed}
                              AND trace_id IN (SELECT trace FROM bad_traces)
                        ) AS raw INNER JOIN bad_traces AS bt
                            ON bt.trace = raw.trace AND bt.owner = raw.owner AND bt.began = raw.start_ns
                        GROUP BY owner, trace
                    ) AS t GROUP BY owner
                ) AS parts GROUP BY k
            )""")
            merged_selects.append("ifNull(m_l.avg_trace_latency, 0) AS avg_trace_latency")
            merged_joins.append(f"""LEFT JOIN (
                SELECT k, avg(took) AS avg_trace_latency FROM (
                    SELECT k, trace, max(duration_ms) AS took FROM (
                        SELECT ms.k AS k, ms.trace AS trace, ms.start_ns AS start_ns, ms.duration_ms AS duration_ms
                        FROM (
                            SELECT umap.survivor AS k, raw.trace AS trace, raw.start_ns AS start_ns, raw.duration_ms AS duration_ms
                            FROM (
                                SELECT user_id AS owner, trace_id AS trace, start_ns, duration_ms
                                FROM spans WHERE (SELECT count() FROM umap) > 0 AND {listed}
                                  AND user_id IN (SELECT any_id FROM umap)
                            ) AS raw INNER JOIN umap ON umap.any_id = raw.owner
                        ) AS ms
                        INNER JOIN (
                            SELECT umap.survivor AS k, f.trace AS trace, min(f.first_ns) AS began
                            FROM merged_facts AS f INNER JOIN umap ON umap.any_id = f.owner
                            GROUP BY k, trace
                        ) AS mb ON mb.k = ms.k AND mb.trace = ms.trace AND mb.began = ms.start_ns
                    ) AS ml GROUP BY k, trace
                ) AS mlt GROUP BY k
            ) AS m_l ON m_l.k = m_u.k""")
            core_selects.append("ifNull(bl.avg_trace_latency, 0) AS avg_trace_latency")
            core_joins.append("LEFT JOIN by_latency AS bl ON bl.k = u.k")
            base_selects.append("round(u.avg_trace_latency, 2) AS avg_trace_latency")

        extra_cte_sql = (",\n        " + ",\n        ".join(extra_ctes)) if extra_ctes else ""
        merged_select_sql = (",\n            " + ", ".join(merged_selects)) if merged_selects else ""
        merged_join_sql = ("\n        " + "\n        ".join(merged_joins)) if merged_joins else ""
        core_select_sql = (",\n            " + ", ".join(core_selects)) if core_selects else ""
        core_join_sql = ("\n        " + "\n        ".join(core_joins)) if core_joins else ""
        base_select_sql = (",\n            " + ", ".join(base_selects)) if base_selects else ""

        if early_day or early_session or early_latency:
            merged_facts_cte = f"""merged_facts AS (
            SELECT user_id AS owner, session_id AS session, trace_id AS trace, toStartOfDay(start_ns) AS bucket,
                count() AS spans_count, min(start_ns) AS first_ns, max(start_ns) AS last_start_ns,
                max(end_ns) AS last_end_ns, sumIf(cost_usd, {_ADDS}) AS cost,
                sumIf(input_tokens, {_ADDS}) AS input_tokens,
                sumIf(output_tokens, {_ADDS}) AS output_tokens,
                countIf({PRICED_SQL}) AS priced, countIf({_ADDS} AND {_NO_PRICE} AND {_BILLABLE}) AS unpriced,
                countIf(kind = 'LLM') AS calls, countIf(kind = 'GUARDRAIL') AS guards,
                countIf(status = 'ERROR') AS errors
            FROM spans
            WHERE (SELECT count() FROM umap) > 0 AND {listed} AND user_id IN (SELECT any_id FROM umap)
            GROUP BY owner, session, trace, bucket
        ), """
            merged_source = "merged_facts AS f"
        else:
            merged_facts_cte = ""
            merged_source = f"""(
                    SELECT user_id AS owner, trace_id AS trace,
                        count() AS spans_count, max(start_ns) AS last_start_ns, max(end_ns) AS last_end_ns,
                        sumIf(cost_usd, {_ADDS}) AS cost,
                        sumIf(input_tokens, {_ADDS}) AS input_tokens,
                        sumIf(output_tokens, {_ADDS}) AS output_tokens,
                        countIf({PRICED_SQL}) AS priced, countIf({_ADDS} AND {_NO_PRICE} AND {_BILLABLE}) AS unpriced,
                        countIf(kind = 'LLM') AS calls, countIf(kind = 'GUARDRAIL') AS guards,
                        countIf(status = 'ERROR') AS errors
                    FROM spans
                    WHERE (SELECT count() FROM umap) > 0 AND {listed} AND user_id IN (SELECT any_id FROM umap)
                    GROUP BY owner, trace
                ) AS f"""

        ctes = f"""WITH {repeating_ctes(scope)},
        umap AS (
            SELECT any_id, survivor FROM {users_map} AS u
        ), smap AS (
            SELECT any_id, survivor FROM {sessions_map} AS s
        ), by_user_base AS (
            SELECT user_id AS k,
                max(end_ns) AS last_end, max(start_ns) AS last_start,
                uniqExact(trace_id) AS num_traces, count() AS num_spans,
                sumIf(cost_usd, {_ADDS}) AS known_cost,
                sumIf(input_tokens, {_ADDS}) AS input_tokens,
                sumIf(output_tokens, {_ADDS}) AS output_tokens,
                countIf({PRICED_SQL}) AS known_cost_fact_count,
                countIf({_ADDS} AND {_NO_PRICE} AND {_BILLABLE}) AS unknown_cost_fact_count,
                countIf(kind = 'LLM') AS num_llm_calls
            FROM spans WHERE {listed} GROUP BY k
        ), by_errors AS (
            SELECT user_id AS k, uniqExact(trace_id) AS num_traces_with_errors
            FROM spans WHERE {listed} AND status = 'ERROR' GROUP BY k
        ), by_guards AS (
            SELECT user_id AS k, uniqExact(trace_id) AS num_guardrails_triggered
            FROM spans WHERE {listed} AND kind = 'GUARDRAIL' GROUP BY k
        ), {merged_facts_cte}merged_core AS (
            SELECT m_u.k AS k, m_u.last_active AS last_active, m_u.num_traces AS num_traces,
                m_u.num_spans AS num_spans, m_u.known_cost AS known_cost,
                m_u.input_tokens AS input_tokens, m_u.output_tokens AS output_tokens,
                m_u.known_cost_fact_count AS known_cost_fact_count,
                m_u.unknown_cost_fact_count AS unknown_cost_fact_count,
                m_u.num_llm_calls AS num_llm_calls,
                m_u.num_guardrails_triggered AS num_guardrails_triggered,
                m_u.num_traces_with_errors AS num_traces_with_errors{merged_select_sql}
            FROM (
                SELECT k, max(trace_end) AS last_active, count() AS num_traces,
                    sum(trace_spans) AS num_spans, sum(trace_cost) AS known_cost,
                    sum(trace_input) AS input_tokens, sum(trace_output) AS output_tokens,
                    sum(trace_priced) AS known_cost_fact_count,
                    sum(trace_unpriced) AS unknown_cost_fact_count,
                    sum(trace_calls) AS num_llm_calls,
                    countIf(trace_guards > 0) AS num_guardrails_triggered,
                    countIf(trace_errors > 0) AS num_traces_with_errors
                FROM (
                    SELECT umap.survivor AS k, f.trace AS trace,
                        max(greatest(ifNull(f.last_end_ns, f.last_start_ns), f.last_start_ns)) AS trace_end,
                        sum(f.spans_count) AS trace_spans, sum(f.cost) AS trace_cost,
                        sum(f.input_tokens) AS trace_input, sum(f.output_tokens) AS trace_output,
                        sum(f.priced) AS trace_priced, sum(f.unpriced) AS trace_unpriced,
                        sum(f.calls) AS trace_calls, sum(f.guards) AS trace_guards,
                        sum(f.errors) AS trace_errors
                    FROM {merged_source} INNER JOIN umap ON umap.any_id = f.owner
                    GROUP BY k, trace
                ) AS mbt GROUP BY k
            ) AS m_u{merged_join_sql}
        ), unpriced_rep AS (
            SELECT trace_id AS t, span_id AS s FROM spans
            WHERE (SELECT count() FROM repeating) > 0 AND {listed} AND {_WRAPPER} AND {_NO_PRICE}
              AND trace_id IN (SELECT repeat_trace FROM repeating)
        ), deduct_u AS (
            SELECT ifNull(umap.survivor, again.user_id) AS k,
                sum(-again.cost_usd) AS cost, sum(-again.input_tokens) AS input_tokens,
                sum(-again.output_tokens) AS output_tokens,
                sum(if(ur.s IS NOT NULL, 0, -1)) AS priced,
                sum(if(ur.s IS NOT NULL AND again.input_tokens + again.output_tokens > 0, -1, 0)) AS unpriced
            FROM (
                SELECT user_id, trace_id AS trace, span_id AS span, cost_usd, input_tokens, output_tokens
                FROM spans WHERE (SELECT count() FROM repeating) > 0 AND {listed} AND {_WRAPPER}
                  AND trace_id IN (SELECT repeat_trace FROM repeating)
            ) AS again
            INNER JOIN (
                SELECT repeat_trace, repeat_span FROM repeating GROUP BY repeat_trace, repeat_span
            ) AS proven ON proven.repeat_trace = again.trace AND proven.repeat_span = again.span
            LEFT JOIN unpriced_rep AS ur ON ur.t = again.trace AND ur.s = again.span
            LEFT JOIN umap ON umap.any_id = again.user_id
            GROUP BY k
        ), named AS (
            SELECT ifNull(umap.survivor, known.uid) AS k, min(known.pid) AS project_id,
                argMax(known.label, tuple(known.version, known.uid)) AS user_id,
                argMax(known.label_type, tuple(known.version, known.uid)) AS user_id_type,
                argMax(known.label_hash, tuple(known.version, known.uid)) AS user_id_hash,
                min(known.seen_ns) AS activated_at
            FROM (
                SELECT end_user_id AS uid, project_id AS pid, user_id AS label,
                    user_id_type AS label_type, user_id_hash AS label_hash, version,
                    toUnixTimestamp64Nano(first_seen) AS seen_ns
                FROM {USER_TABLE} WHERE {project} AND is_deleted = 0{of_organization}
            ) AS known
            LEFT JOIN umap ON umap.any_id = known.uid
            GROUP BY k
        ){extra_cte_sql}, core_users AS (
            SELECT u.k AS k,
                greatest(ifNull(u.last_end, u.last_start), u.last_start) AS last_active,
                u.num_traces AS num_traces, u.num_spans AS num_spans,
                u.known_cost AS known_cost, u.input_tokens AS input_tokens, u.output_tokens AS output_tokens,
                u.known_cost_fact_count AS known_cost_fact_count,
                u.unknown_cost_fact_count AS unknown_cost_fact_count,
                u.num_llm_calls AS num_llm_calls,
                ifNull(bg.num_guardrails_triggered, 0) AS num_guardrails_triggered,
                ifNull(be.num_traces_with_errors, 0) AS num_traces_with_errors{core_select_sql}
            FROM by_user_base AS u
            LEFT JOIN by_errors AS be ON be.k = u.k
            LEFT JOIN by_guards AS bg ON bg.k = u.k{core_join_sql}
            WHERE (SELECT count() FROM umap) = 0 OR u.k NOT IN (SELECT any_id FROM umap)
            UNION ALL
            SELECT * FROM merged_core
        ), page_base AS (
            SELECT named.project_id AS project_id, named.user_id AS user_id,
                u.k AS end_user_id, named.user_id_type AS user_id_type,
                named.user_id_hash AS user_id_hash, named.activated_at AS activated_at,
                u.last_active AS last_active, u.num_traces AS num_traces,
                u.num_spans AS num_spans,
                u.num_llm_calls AS num_llm_calls,
                u.num_guardrails_triggered AS num_guardrails_triggered,
                u.num_traces_with_errors AS num_traces_with_errors,
                u.input_tokens + ifNull(d.input_tokens, 0) AS input_tokens,
                u.output_tokens + ifNull(d.output_tokens, 0) AS output_tokens,
                (u.input_tokens + ifNull(d.input_tokens, 0))
                    + (u.output_tokens + ifNull(d.output_tokens, 0)) AS total_tokens,
                round(u.known_cost + ifNull(d.cost, 0), 12) AS cost_known_subtotal,
                if(u.unknown_cost_fact_count + ifNull(d.unpriced, 0) > 0, NULL,
                    round(u.known_cost + ifNull(d.cost, 0), 12)) AS total_cost,
                u.known_cost_fact_count + ifNull(d.priced, 0) AS known_cost_fact_count,
                u.unknown_cost_fact_count + ifNull(d.unpriced, 0) AS unknown_cost_fact_count{base_select_sql}
            FROM core_users AS u INNER JOIN named ON named.k = u.k
            LEFT JOIN deduct_u AS d ON d.k = u.k
        )"""  # noqa: S608 - fragments built in code; values are bound
        return ctes, listed

    def build(self) -> tuple[str, dict[str, Any]]:
        """One row per user, the last active first. ``total_cost`` is NULL when
        a call has no known price; ``cost_known_subtotal`` is what is known. The
        latency of a trace is that of its first span, or of the longest of those
        that start together: naming the root needs ``parent_span_id``."""
        params = dict(self.params)
        order = self._order()
        early = self._early_columns(include_sort=True)
        early_day = "num_active_days" in early
        early_session = bool({"num_sessions", "avg_session_duration"} & early)
        early_latency = "avg_trace_latency" in early
        ctes, listed = self._users(
            params,
            early_day=early_day,
            early_session=early_session,
            early_latency=early_latency,
        )
        conditions = self._row_conditions(params)
        page_sql = self.pagination(self.page_number, self.page_size, params)
        if early_day and early_session and early_latency:
            return f"""{ctes}
        SELECT *, count() OVER () AS total_count FROM page_base WHERE {conditions}
        ORDER BY {order} {page_sql}""", params

        deferred_ctes = [
            f"""paged AS (
            SELECT *, count() OVER () AS total_count FROM page_base WHERE {conditions}
            ORDER BY {order} {page_sql}
        )""",
            """page_raw_ids AS (
            SELECT end_user_id AS raw_id FROM paged
            UNION ALL
            SELECT any_id AS raw_id FROM umap WHERE survivor IN (SELECT end_user_id FROM paged)
        )""",
            f"""page_spans AS (
            SELECT ifNull(umap.survivor, raw.owner) AS k, raw.session AS session, raw.trace AS trace,
                raw.start_ns AS start_ns, raw.end_ns AS end_ns, raw.duration_ms AS duration_ms,
                toStartOfDay(raw.start_ns) AS bucket
            FROM (
                SELECT user_id AS owner, session_id AS session, trace_id AS trace,
                    start_ns, end_ns, duration_ms
                FROM spans WHERE (SELECT count() FROM paged) > 0 AND {listed}
                  AND user_id IN (SELECT raw_id FROM page_raw_ids)
            ) AS raw LEFT JOIN umap ON umap.any_id = raw.owner
        )""",
        ]
        deferred_joins: list[str] = []
        if not early_day:
            deferred_ctes.append("""page_day AS (
            SELECT k, uniqExact(bucket) AS num_active_days FROM page_spans GROUP BY k
        )""")
            deferred_joins.append("LEFT JOIN page_day AS pd ON pd.k = p.end_user_id")
        if not early_session:
            deferred_ctes.append(f"""page_session AS (
            SELECT k, count() AS num_sessions, avg(seconds) AS avg_session_duration FROM (
                SELECT ps.k AS k, ifNull(smap.survivor, ps.session) AS sid,
                    (max(greatest(ifNull(ps.end_ns, ps.start_ns), ps.start_ns)) - min(ps.start_ns)) / 1000000000.0 AS seconds
                FROM page_spans AS ps LEFT JOIN smap ON smap.any_id = ps.session
                WHERE ps.session != '' AND ps.session != '{NIL_ID}'
                GROUP BY k, sid
            ) AS pss GROUP BY k
        )""")
            deferred_joins.append("LEFT JOIN page_session AS ps ON ps.k = p.end_user_id")
        if not early_latency:
            deferred_ctes.append("""page_latency AS (
            SELECT k, avg(took) AS avg_trace_latency FROM (
                SELECT k, trace, max(duration_ms) AS took FROM (
                    SELECT ps.k AS k, ps.trace AS trace, ps.start_ns AS start_ns,
                        ps.duration_ms AS duration_ms
                    FROM page_spans AS ps
                    INNER JOIN (
                        SELECT k, trace, min(start_ns) AS began FROM page_spans GROUP BY k, trace
                    ) AS b ON b.k = ps.k AND b.trace = ps.trace AND b.began = ps.start_ns
                ) AS pl GROUP BY k, trace
            ) AS plt GROUP BY k
        )""")
            deferred_joins.append("LEFT JOIN page_latency AS pl ON pl.k = p.end_user_id")

        day_col = "p.num_active_days AS num_active_days" if early_day else "pd.num_active_days AS num_active_days"
        sess_cols = (
            "p.num_sessions AS num_sessions, p.avg_session_duration AS avg_session_duration"
            if early_session
            else "ifNull(ps.num_sessions, 0) AS num_sessions, round(ifNull(ps.avg_session_duration, 0), 2) AS avg_session_duration"
        )
        lat_col = (
            "p.avg_trace_latency AS avg_trace_latency"
            if early_latency
            else "round(ifNull(pl.avg_trace_latency, 0), 2) AS avg_trace_latency"
        )
        deferred_sql = ",\n        ".join(deferred_ctes)
        return f"""{ctes},
        {deferred_sql}
        SELECT p.project_id AS project_id, p.user_id AS user_id, p.end_user_id AS end_user_id,
            p.user_id_type AS user_id_type, p.user_id_hash AS user_id_hash,
            p.activated_at AS activated_at, p.last_active AS last_active,
            p.num_traces AS num_traces, p.num_spans AS num_spans,
            {sess_cols}, {lat_col}, {day_col},
            p.num_llm_calls AS num_llm_calls,
            p.num_guardrails_triggered AS num_guardrails_triggered,
            p.num_traces_with_errors AS num_traces_with_errors,
            p.input_tokens AS input_tokens, p.output_tokens AS output_tokens,
            p.total_tokens AS total_tokens, p.cost_known_subtotal AS cost_known_subtotal,
            p.total_cost AS total_cost, p.known_cost_fact_count AS known_cost_fact_count,
            p.unknown_cost_fact_count AS unknown_cost_fact_count,
            p.total_count AS total_count
        FROM paged AS p
        {" ".join(deferred_joins)}
        ORDER BY {order}""", params

    def build_count_query(self) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        early = self._early_columns(include_sort=False)
        ctes, _ = self._users(
            params,
            early_day="num_active_days" in early,
            early_session=bool({"num_sessions", "avg_session_duration"} & early),
            early_latency="avg_trace_latency" in early,
        )
        conditions = self._row_conditions(params)
        return f"{ctes} SELECT count() AS count FROM page_base WHERE {conditions}", params

    def build_eval_query(self, end_user_ids: list[str], *, eval_config_ids: list[str] | None = None) -> tuple[str, dict[str, Any]]:
        """How many evals the traces of each user have, of the builder's own
        eval configs. Both sides are grouped by trace before they are joined,
        so an eval counts once however many spans its trace has."""
        configs = id_list(eval_config_ids or self.eval_config_ids)
        if not end_user_ids or not configs:
            return "", {}
        params = {**self.params, "user_ids": [stored_id(value) for value in id_list(end_user_ids)]}
        evals = evals_of_configs_sql(configs, params)
        return f"""SELECT ifNull(users.survivor, user_traces.trace_user) AS user_id, sum(trace_evals.n) AS eval_count
        FROM (
            SELECT trace_id AS user_trace, user_id AS trace_user FROM {self.TABLE}
            WHERE {self.project_where()} AND user_id IN {every_id_sql(USER_REMAP, "{user_ids:Array(String)}")}
            GROUP BY user_trace, trace_user
        ) AS user_traces
        LEFT JOIN {survivor_map_sql(USER_REMAP, self.project_predicate())} AS users ON users.any_id = user_traces.trace_user
        INNER JOIN (
            SELECT trace_id AS eval_trace, count() AS n FROM {EVAL_TABLE}
            WHERE {evals} GROUP BY eval_trace
        ) AS trace_evals ON trace_evals.eval_trace = user_traces.user_trace
        GROUP BY user_id ORDER BY user_id""", params

    @staticmethod
    def format_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
        """``{"table": [...], "total_count": n}``, as the Users API returns it."""
        table = []
        for row in rows:
            known, unknown = (int(row.get(f"{kind}_cost_fact_count") or 0) for kind in ("known", "unknown"))
            subtotal = float(row.get("cost_known_subtotal") or 0)
            table.append({
                "user_id": row.get("user_id"),
                "end_user_id": row.get("end_user_id"),
                "project_id": row.get("project_id"),
                "user_id_type": row.get("user_id_type") or None,
                "user_id_hash": row.get("user_id_hash") or None,
                "activated_at": _iso(row.get("activated_at")),
                "last_active": _iso(row.get("last_active")),
                "total_cost": round(subtotal, 6),
                **{name: int(row.get(name) or 0) for name in _COUNTS},
                "avg_session_duration": row.get("avg_session_duration") or 0,
                "avg_trace_latency": row.get("avg_trace_latency") or 0,
                "cost_coverage": {
                    "status": "complete" if not unknown else "partial" if known else "unknown",
                    "known_subtotal": subtotal, "known_fact_count": known, "unknown_fact_count": unknown,
                },
            })
        return {"table": table, "total_count": int(rows[0].get("total_count") or 0) if rows else 0}


UserListQueryBuilderV2 = UserListQueryBuilder

__all__ = ["UserListQueryBuilder", "UserListQueryBuilderV2"]
