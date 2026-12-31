"""The graph of one metric of a project's sessions."""

from __future__ import annotations

from typing import Any

from tracer.services.read_deadlines import ReadDeadline
from tracer.services.read_deadlines.graph_metric_statistic import with_metric_statistic

from .graph_dispatch import (
    _COMPLETE,
    _execute,
    expand_topic,
    fetch_annotation_graph_ch,
    fetch_eval_graph_ch,
)

SESSION_GRAPH_WALL_DEADLINE_MS = 5000
_METRIC_IDS = {
    "latency_ms": "latency",
    "duration": "avg_duration",
    "sessions": "session_count",
}


def session_graph_metric_id(metric_id: str) -> str:
    return _METRIC_IDS.get(str(metric_id), str(metric_id))


def session_latency_may_inline(*, analytics: Any, project_id: str, filters: list[dict[str, Any]]) -> bool:
    del analytics, project_id, filters
    return True


def fetch_session_graph_ch(*, analytics: Any, project_id: str, filters: list[dict[str, Any]], interval: str, req_data_config: dict[str, Any], wall_deadline_ms: int = SESSION_GRAPH_WALL_DEADLINE_MS, refresh: bool = False, organization_id: str | None = None, workspace_id: str | None = None) -> dict[str, Any]:
    """The metric the request names, over the sessions its filters choose: the
    same sessions, and the same totals, as the list beside the graph."""
    kind = str(req_data_config.get("type") or "SYSTEM_METRIC").upper()
    if kind in {"EVAL", "ANNOTATION"}:
        fetch = fetch_eval_graph_ch if kind == "EVAL" else fetch_annotation_graph_ch
        return fetch(analytics=analytics, project_id=project_id, filters=filters, interval=interval, req_data_config=req_data_config, observe_type="trace", timeout_ms=wall_deadline_ms, refresh=refresh, aggregation_context="session", organization_id=organization_id, workspace_id=workspace_id)
    if kind != "SYSTEM_METRIC":
        raise ValueError("Unsupported session graph metric type")
    from .query_builders.session_user_view_helpers import (
        SESSION_SYSTEM_METRICS,
        session_page,
        session_series_points,
    )

    metric = session_graph_metric_id(req_data_config.get("id") or req_data_config.get("metric_id") or "session_count")
    if metric not in SESSION_SYSTEM_METRICS:
        raise ValueError("Unsupported session system metric")
    deadline = ReadDeadline.start(wall_deadline_ms)
    page = session_page(str(project_id), expand_topic(project_id, filters))
    sql, params = page.series(metric, interval)
    rows = _execute(analytics, sql, params, deadline)
    graph = {"metric_name": metric, "data": session_series_points(rows, metric, interval, page.window), **_COMPLETE}
    return with_metric_statistic({**graph, "query_provenance": "exact_snapshot", "query_count": 1, "query_rows_returned": len(rows)}, "session", metric)


__all__ = ["SESSION_GRAPH_WALL_DEADLINE_MS", "fetch_session_graph_ch", "session_graph_metric_id", "session_latency_may_inline"]
