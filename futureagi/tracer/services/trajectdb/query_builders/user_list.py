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
    TrajectDbFilterCompiler,
    UnknownFilterColumnError,
    normalize_filter_op,
    span_filters,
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
from .user_usage import one_user_sql, user_usage_ctes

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

    def _users(self, params: dict[str, Any]) -> str:
        """``WITH ... SELECT``: every user that meets the filters."""
        if self.organization_id:
            params["organization_id"] = self.organization_id
        project = self.project_predicate()
        of_organization = " AND org_id IN ({organization_id:String}, '')" if self.organization_id else ""
        spans = [item for item in self.filters if not self._is_output_filter(item)]
        scope, owned, matching = self.span_scope(params), self._owned(params), span_filters(spans, params)
        ctes = user_usage_ctes(scope, owned, matching, "toStartOfDay(start_ns)")
        users_map, sessions_map = (survivor_map_sql(table, project) for table in (USER_REMAP, SESSION_REMAP))
        # A CTE is read again wherever it is named, so what takes no usage back asks
        # ``facts`` and not ``used``.
        return f"""WITH {ctes}, by_trace AS (
            SELECT ifNull(users.survivor, used.owner) AS k, used.trace_id AS trace_id,
                max(greatest(ifNull(used.last_end_ns, used.last_start_ns), used.last_start_ns)) AS trace_end,
                sum(used.spans_count) AS trace_spans, sum(used.cost) AS trace_cost,
                sum(used.input_tokens) AS trace_input, sum(used.output_tokens) AS trace_output,
                sum(used.priced) AS trace_priced, sum(used.unpriced) AS trace_unpriced,
                sum(used.calls) AS trace_calls, sum(used.guards) AS trace_guards,
                sum(used.errors) AS trace_errors
            FROM used LEFT JOIN {users_map} AS users ON users.any_id = used.owner
            GROUP BY k, trace_id
        ), by_user AS (
            SELECT k, max(trace_end) AS last_active, count() AS num_traces,
                sum(trace_spans) AS num_spans, sum(trace_cost) AS known_cost,
                sum(trace_input) AS input_tokens, sum(trace_output) AS output_tokens,
                sum(trace_priced) AS known_cost_fact_count,
                sum(trace_unpriced) AS unknown_cost_fact_count,
                sum(trace_calls) AS num_llm_calls,
                countIf(trace_guards > 0) AS num_guardrails_triggered,
                countIf(trace_errors > 0) AS num_traces_with_errors
            FROM by_trace GROUP BY k
        ), timed AS (
            SELECT user_id AS owner, trace_id, start_ns, duration_ms
            FROM spans WHERE {scope} AND {owned} AND ({matching})
        ), begun AS (
            SELECT owner, trace_id, min(first_ns) AS began FROM facts GROUP BY owner, trace_id
        ), by_latency AS (
            SELECT k, avg(took) AS avg_trace_latency FROM (
                SELECT ifNull(users.survivor, first_spans.owner) AS k, first_spans.trace_id AS trace_id,
                    argMin(first_spans.took, first_spans.began) AS took
                FROM (
                    SELECT timed.owner AS owner, timed.trace_id AS trace_id,
                        begun.began AS began, max(timed.duration_ms) AS took
                    FROM timed INNER JOIN begun ON begun.trace_id = timed.trace_id
                        AND begun.owner = timed.owner AND begun.began = timed.start_ns
                    GROUP BY owner, trace_id, began
                ) AS first_spans
                LEFT JOIN {users_map} AS users ON users.any_id = first_spans.owner
                GROUP BY k, trace_id
            ) AS traces_of_users GROUP BY k
        ), by_day AS (
            SELECT ifNull(users.survivor, facts.owner) AS k, uniqExact(facts.bucket) AS num_active_days
            FROM facts LEFT JOIN {users_map} AS users ON users.any_id = facts.owner GROUP BY k
        ), by_session AS (
            SELECT k, count() AS num_sessions, avg(seconds) AS avg_session_duration
            FROM (
                SELECT ifNull(users.survivor, facts.owner) AS k,
                    ifNull(sessions.survivor, facts.session) AS sid,
                    (max(greatest(ifNull(facts.last_end_ns, facts.last_start_ns), facts.last_start_ns))
                        - min(facts.first_ns)) / 1000000000.0 AS seconds
                FROM facts LEFT JOIN {users_map} AS users ON users.any_id = facts.owner
                LEFT JOIN {sessions_map} AS sessions ON sessions.any_id = facts.session
                WHERE facts.session != '' AND facts.session != '{NIL_ID}' GROUP BY k, sid
            ) AS sessions_of_users GROUP BY k
        ), named AS (
            SELECT ifNull(users.survivor, known.uid) AS k, min(known.pid) AS project_id,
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
            LEFT JOIN {users_map} AS users ON users.any_id = known.uid
            GROUP BY k
        ), listed AS (
            SELECT named.project_id AS project_id, named.user_id AS user_id,
                by_user.k AS end_user_id, named.user_id_type AS user_id_type,
                named.user_id_hash AS user_id_hash, named.activated_at AS activated_at,
                by_user.last_active AS last_active, by_user.num_traces AS num_traces,
                by_user.num_spans AS num_spans,
                ifNull(by_session.num_sessions, 0) AS num_sessions,
                round(ifNull(by_session.avg_session_duration, 0), 2) AS avg_session_duration,
                round(ifNull(by_latency.avg_trace_latency, 0), 2) AS avg_trace_latency,
                by_day.num_active_days AS num_active_days,
                by_user.num_llm_calls AS num_llm_calls,
                by_user.num_guardrails_triggered AS num_guardrails_triggered,
                by_user.num_traces_with_errors AS num_traces_with_errors,
                by_user.input_tokens AS input_tokens, by_user.output_tokens AS output_tokens,
                by_user.input_tokens + by_user.output_tokens AS total_tokens,
                round(by_user.known_cost, 12) AS cost_known_subtotal,
                if(by_user.unknown_cost_fact_count > 0, NULL, round(by_user.known_cost, 12)) AS total_cost,
                by_user.known_cost_fact_count AS known_cost_fact_count,
                by_user.unknown_cost_fact_count AS unknown_cost_fact_count
            FROM by_user INNER JOIN named ON named.k = by_user.k
            LEFT JOIN by_day ON by_day.k = by_user.k
            LEFT JOIN by_latency ON by_latency.k = by_user.k
            LEFT JOIN by_session ON by_session.k = by_user.k
        )"""  # noqa: S608 - fragments built in code; values are bound

    def build(self) -> tuple[str, dict[str, Any]]:
        """One row per user, the last active first. ``total_cost`` is NULL when
        a call has no known price; ``cost_known_subtotal`` is what is known. The
        latency of a trace is that of its first span, or of the longest of those
        that start together: naming the root needs ``parent_span_id``."""
        params = dict(self.params)
        users, conditions = self._users(params), self._row_conditions(params)
        return f"""{users}
        SELECT *, count() OVER () AS total_count FROM listed WHERE {conditions}
        ORDER BY {self._order()} {self.pagination(self.page_number, self.page_size, params)}""", params

    def build_count_query(self) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        users, conditions = self._users(params), self._row_conditions(params)
        return f"{users} SELECT count() AS count FROM listed WHERE {conditions}", params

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
                "user_id_type": row.get("user_id_type"),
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
