"""Whole-session detail SQL over direct TrajectDB span rows."""

from __future__ import annotations

from typing import Any

from .base import BaseQueryBuilder, SPAN_TABLE


def _params(project_id: str, session_group_ids: list[str] | tuple[str, ...]) -> dict[str, Any]:
    if not project_id or not session_group_ids:
        raise ValueError("Session detail requires explicit project and group scope")
    return {"project_id": str(project_id), "session_group_ids": tuple(dict.fromkeys(str(value) for value in session_group_ids))}


def build_session_detail_aggregate_query(project_id: str, session_group_ids: list[str] | tuple[str, ...]) -> tuple[str, dict[str, Any]]:
    params = _params(project_id, session_group_ids)
    sql = """SELECT min(start_ns) AS session_start, max(end_ns) AS session_end,
        sumKahan(ifNull(cost_usd, 0)) AS total_cost,
        sum(ifNull(input_tokens, 0) + ifNull(output_tokens, 0)) AS total_tokens,
        uniqExact(trace_id) AS total_traces, any(user_id) AS end_user_id,
        countIf(cost_unknown = 0) AS known_cost_count,
        countIf(cost_unknown != 0) AS unknown_cost_count
    FROM spans
    WHERE project_id = {project_id:String}
      AND session_id IN {session_group_ids:Array(String)}
      AND ifNull(is_deleted, 0) = 0"""
    return sql, params


def build_session_detail_traces_query(project_id: str, session_group_ids: list[str] | tuple[str, ...], *, limit: int, offset: int, total_traces: int | None = None) -> tuple[str, dict[str, Any]]:
    if type(limit) is not int or limit <= 0 or type(offset) is not int or offset < 0:
        raise ValueError("Session detail pagination must be positive limit/nonnegative offset")
    params = _params(project_id, session_group_ids); params.update({"limit": limit, "offset": offset})
    sql = """SELECT trace_id, min(start_ns) AS trace_start, max(end_ns) AS trace_end,
        anyIf(input_text, input_text != '') AS input, anyIf(output_text, output_text != '') AS output,
        sum(ifNull(input_tokens, 0) + ifNull(output_tokens, 0)) AS total_tokens,
        sumKahan(ifNull(cost_usd, 0)) AS total_cost,
        countIf(kind = 'tool') AS tool_count, countIf(kind = 'tool' AND status = 'ERROR') AS failed_tool_count
    FROM spans
    WHERE project_id = {project_id:String}
      AND session_id IN {session_group_ids:Array(String)}
      AND ifNull(is_deleted, 0) = 0
    GROUP BY trace_id ORDER BY trace_start, trace_id
    LIMIT {limit:UInt64} OFFSET {offset:UInt64}"""
    return sql, params


class SessionDetailQueryBuilder(BaseQueryBuilder):
    def __init__(self, *args: Any, session_ids: list[str] | tuple[str, ...] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs); self.session_ids = tuple(session_ids or ())
    def build(self) -> tuple[str, dict[str, Any]]: return build_session_detail_aggregate_query(self.project_id or self.project_ids[0], self.session_ids)
    def build_aggregate_query(self) -> tuple[str, dict[str, Any]]: return self.build()
    def build_traces_query(self, *, limit: int, offset: int, total_traces: int | None = None) -> tuple[str, dict[str, Any]]: return build_session_detail_traces_query(self.project_id or self.project_ids[0], self.session_ids, limit=limit, offset=offset, total_traces=total_traces)


SessionDetailQueryBuilderV2 = SessionDetailQueryBuilder

__all__ = ["SessionDetailQueryBuilder", "SessionDetailQueryBuilderV2", "build_session_detail_aggregate_query", "build_session_detail_traces_query"]
