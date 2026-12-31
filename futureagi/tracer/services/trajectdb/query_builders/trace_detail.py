"""Trace detail SQL and pure-Python summary helpers."""

from __future__ import annotations

from collections import Counter
from typing import Any, TypedDict

from tracer.services.trajectdb.span_reader import billable_spans

from .base import BaseQueryBuilder, SPAN_TABLE
from .trace_usage import CaptureCoverage, capture_coverage_from_counts, usage_span


class TraceDetail(TypedDict, total=False):
    trace: dict[str, Any]
    observation_spans: list[dict[str, Any]]
    summary: dict[str, Any]
    graph: dict[str, Any]
    capture_coverage: CaptureCoverage


def compute_trace_capture_coverage(spans_tree: list[dict[str, Any]]) -> CaptureCoverage:
    rows: list[dict[str, Any]] = []
    stack = list(spans_tree)
    while stack:
        row = stack.pop(); span = row.get("observation_span") or row.get("observationSpan") or {}; rows.append(span); stack.extend(row.get("children", []))
    return capture_coverage_from_counts(sum(1 for row in rows if row.get("cost_unknown") in {0, False} and row.get("cost_usd", row.get("cost", 0))), sum(1 for row in rows if row.get("cost_unknown") in {1, True}), len(rows))


def compute_trace_summary_and_graph(spans_tree: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    rows: list[tuple[dict[str, Any], str | None]] = []; stack = [(entry, None) for entry in reversed(spans_tree)]
    while stack:
        entry, parent = stack.pop(); span = entry.get("observation_span") or entry.get("observationSpan") or {}; rows.append((span, parent)); children = entry.get("children", [])
        stack.extend((child, str(span.get("id") or span.get("span_id") or "")) for child in reversed(children))
    nodes = [{"id": str(span.get("id") or span.get("span_id") or ""), "name": span.get("name", ""), "type": span.get("observation_type", span.get("kind", "unknown")), "latency_ms": span.get("latency_ms", span.get("duration_ms", 0)), "tokens": span.get("total_tokens", 0), "status": span.get("status")} for span, _ in rows]
    edges = [{"from": parent, "to": str(span.get("id") or span.get("span_id") or "")} for span, parent in rows if parent]
    # Usage counts by the rule of the trace page: an agent span that repeats its
    # calls adds nothing, and a cost with an unknown part is no price.
    counted, cost_unknown = billable_spans([{**usage_span(span), "parent_span_id": parent or ""} for span, parent in rows])
    total_cost = None if cost_unknown else sum(float(row["cost"] or 0) for row in counted)
    summary = {"total_spans": len(rows), "total_duration_ms": max((float(span.get("duration_ms", span.get("latency_ms", 0)) or 0) for span, parent in rows if parent is None), default=0), "total_tokens": sum(int(row["total_tokens"]) for row in counted), "total_prompt_tokens": sum(int(row["prompt_tokens"]) for row in counted), "total_completion_tokens": sum(int(row["completion_tokens"]) for row in counted), "total_cost": total_cost, "error_count": sum(1 for span, _ in rows if str(span.get("status", "")).upper() == "ERROR")}
    summary["span_type_counts"] = dict(Counter(node["type"] for node in nodes))
    return summary, {"nodes": nodes, "edges": edges}


class TraceDetailQueryBuilder(BaseQueryBuilder):
    TABLE = SPAN_TABLE
    def __init__(self, *args: Any, trace_id: str | None = None, **kwargs: Any) -> None: super().__init__(*args, **kwargs); self.trace_id = trace_id
    def build(self) -> tuple[str, dict[str, Any]]:
        if not self.trace_id: raise ValueError("trace_id is required")
        self.params["trace_id"] = self.trace_id
        return f"SELECT project_id, trace_id, span_id AS id, parent_span_id, name, kind, observation_type, status, start_ns, end_ns, duration_ms, cost_usd, cost_unknown, input_tokens, output_tokens, total_tokens, user_id, session_id, trace_session_id, input_text, output_text, input, output, attributes, attributes_extra, tags FROM {self.TABLE} WHERE {self.project_where()} AND trace_id = {{trace_id:String}} ORDER BY start_ns, span_id", dict(self.params)


TraceDetailHandler = TraceDetailQueryBuilder
TraceDetailHandlerV2 = TraceDetailQueryBuilder

__all__ = ["TraceDetail", "TraceDetailHandler", "TraceDetailHandlerV2", "TraceDetailQueryBuilder", "compute_trace_capture_coverage", "compute_trace_summary_and_graph"]
