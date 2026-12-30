"""Which kinds of span call which, over all traces of a window.

A node is every span with the same type and name. An edge is a recorded parent
and child, and a path edge two children of one parent that ran one after the
other: the first ended before the second began. That order was observed, not
recorded as a cause.

Nodes past the 63 largest are drawn as one, and their edges with them, so the
counts stay complete.
"""

from __future__ import annotations

from typing import Any, Final

from .base import BaseQueryBuilder
from .filters import span_filter_leaves
from .time_series import graph_cost_coverage
from .why_decompose import SUMMARY_NAME, USAGE_COLUMNS, usage_ctes

MAX_VISIBLE_NODES: Final = 64
OTHER_NODE_ID: Final = "aggregate:__other_nodes__"
UNNAMED_LABEL: Final = "(unnamed)"
ORDERING_BASIS: Final = "observed_start_order"
_FAILED = "('ERROR', 'ERRORED', 'FAILED')"


class AgentGraphQueryBuilder(BaseQueryBuilder):
    def __init__(self, project_id: str, filters: list[dict[str, Any]] | None = None, observe_type: str = "trace", traces: tuple[str, dict[str, Any]] | None = None, **kwargs: Any) -> None:
        """``traces`` is a statement of the ids of the traces to draw, with its
        parameters, for a caller that has one. Otherwise the filters choose
        them: a trace meets each with any of its spans, and with ``observe_type``
        ``span`` all of them with one."""
        super().__init__(project_id, filters=filters, **kwargs)
        if observe_type not in {"trace", "span"}:
            raise ValueError("an agent graph is of traces or of spans")
        self.observe_type = observe_type
        self.traces = traces

    def _chosen(self, params: dict[str, Any], scope: str) -> str:
        if self.traces is not None:
            sql, values = self.traces
            params.update(values)
            return f" AND trace_id IN ({sql})"
        leaves = span_filter_leaves([item for item in self.filters if not self.is_datetime_filter(item)], params)
        if self.observe_type == "span" and leaves:
            leaves = [" AND ".join(f"({leaf})" for leaf in leaves)]
        return "".join(f" AND trace_id IN (SELECT trace_id FROM spans WHERE {scope} AND ({leaf}) GROUP BY trace_id)" for leaf in leaves)

    def build(self) -> tuple[str, dict[str, Any]]:
        """One statement for nodes and edges, so they are of the same spans. Its
        ``UNION`` is a CTE: at the top its later arms would not see the others.
        The parents are read on their own: that read is slow, 20 us a span, and
        would make each column beside it as slow."""
        params = {**self.params, "visible_nodes": MAX_VISIBLE_NODES - 1}
        window = self.span_scope(params)
        scope = window + self._chosen(params, window)
        # A trace is in the window that its root starts in.
        rooted = "" if self.observe_type == "span" else "WHERE trace_id IN (SELECT trace_id FROM joined WHERE parent = '' GROUP BY trace_id)"
        measured = """count() AS n, sum(took) AS took_sum, sum(tokens) AS tokens_sum, sum(cost) AS cost_sum,
            sum(failed) AS failed_sum, sum(priced) AS priced_sum, sum(unpriced) AS unpriced_sum,
            uniqExact(trace_id) AS traces"""
        sql = f"""WITH plain AS (
            SELECT trace_id, span_id, start_ns, end_ns, duration_ms, name, status, kind, cost_usd,
                input_tokens, output_tokens, attributes['observation_type'] AS span_type,
                attributes['cost_unknown'] AS no_price, attributes['fi.usage.contribution'] AS contribution,
                attributes['fi.usage.scope'] AS usage_scope, attributes['fi.cost.kind'] AS cost_kind,
                attributes['gen_ai.operation.name'] AS operation
            FROM spans WHERE {scope}
        ), parents AS (
            SELECT trace_id AS child_trace, span_id AS child_span, parent_span_id AS parent
            FROM spans WHERE {window} AND parent_span_id IS NOT NULL
        ), can_repeat AS (
            SELECT trace_id AS repeat_id FROM plain
            WHERE kind != 'LLM' AND (name = '{SUMMARY_NAME}' OR operation = 'invoke_agent') GROUP BY repeat_id
        ), live AS (
            SELECT {USAGE_COLUMNS} FROM can_repeat INNER JOIN spans ON trace_id = repeat_id WHERE {window}
        ), {usage_ctes()}, joined AS (
            SELECT trace_id, span_id, parent, node, start_ns, took, failed, done_ns, is_done,
                if(counts, tokens, 0) AS tokens, if(counts, cost_usd, 0) AS cost,
                if(counts AND NOT no_price AND (billable OR has_price), 1, 0) AS priced,
                if(counts AND no_price AND billable, 1, 0) AS unpriced
            FROM (
                SELECT plain.trace_id AS trace_id, plain.span_id AS span_id, ifNull(parents.parent, '') AS parent,
                    concat(if(ifNull(plain.span_type, '') = '', 'unknown', plain.span_type), ':', ifNull(plain.name, '')) AS node,
                    plain.start_ns AS start_ns, ifNull(plain.duration_ms, 0) AS took,
                    if(upper(ifNull(plain.status, '')) IN {_FAILED}, 1, 0) AS failed,
                    greatest(ifNull(plain.end_ns, 0), plain.start_ns + toInt64(ifNull(plain.duration_ms, 0)) * 1000000) AS done_ns,
                    if(plain.end_ns IS NOT NULL OR ifNull(plain.duration_ms, 0) > 0, 1, 0) AS is_done,
                    plain.input_tokens + plain.output_tokens AS tokens, plain.cost_usd AS cost_usd,
                    ifNull(plain.contribution, '') != 'none' AND again.repeat_span IS NULL AS counts,
                    ifNull(plain.no_price, 0) = 1 AS no_price,
                    plain.kind = 'LLM' OR plain.input_tokens > 0 OR plain.output_tokens > 0
                        OR ifNull(plain.usage_scope, '') = 'turn' AS billable,
                    plain.cost_usd != 0 OR ifNull(plain.cost_kind, '') IN ('provider_reported', 'estimated') AS has_price
                FROM plain
                LEFT JOIN parents ON parents.child_trace = plain.trace_id AND parents.child_span = plain.span_id
                LEFT JOIN (
                    SELECT repeat_trace, repeat_span FROM repeats GROUP BY repeat_trace, repeat_span
                ) AS again ON again.repeat_trace = plain.trace_id AND again.repeat_span = plain.span_id
            ) AS told
        ), drawn AS (
            SELECT * FROM joined {rooted}
        ), called AS (
            SELECT child.*, holder.held AS caller
            FROM (SELECT * FROM drawn WHERE parent != '') AS child
            INNER JOIN (SELECT trace_id AS in_trace, span_id AS holds, node AS held FROM drawn) AS holder
                ON holder.in_trace = child.trace_id AND holder.holds = child.parent
        ), steps AS (
            SELECT trace_id, arrayJoin(arrayMap(i -> tuple(tupleElement(line[i], 3), tupleElement(line[i + 1], 3)), arrayFilter(
                i -> tupleElement(line[i], 5) = 1 AND tupleElement(line[i], 4) <= tupleElement(line[i + 1], 1),
                range(1, length(line))))) AS step
            FROM (
                SELECT trace_id, parent, arraySort(groupArray(tuple(start_ns, span_id, node, done_ns, is_done))) AS line
                FROM called GROUP BY trace_id, parent HAVING count() > 1
            ) AS lines
        ), counted AS (
            SELECT 'node' AS row_kind, node AS source, '' AS target, {measured} FROM drawn GROUP BY source
            UNION ALL
            SELECT 'edge' AS row_kind, caller AS source, node AS target, {measured} FROM called GROUP BY source, target
            UNION ALL
            SELECT 'path' AS row_kind, tupleElement(step, 1) AS source, tupleElement(step, 2) AS target,
                count() AS n, 0 AS took_sum, 0 AS tokens_sum, 0 AS cost_sum, 0 AS failed_sum, 0 AS priced_sum,
                0 AS unpriced_sum, uniqExact(trace_id) AS traces
            FROM steps GROUP BY source, target
        ), visible AS (
            SELECT source AS seen FROM counted WHERE row_kind = 'node' ORDER BY n DESC, source LIMIT {{visible_nodes:UInt64}}
        ), folded AS (
            SELECT counted.*, froms.seen IS NOT NULL AS source_seen,
                counted.row_kind = 'node' OR tos.seen IS NOT NULL AS target_seen
            FROM counted LEFT JOIN visible AS froms ON froms.seen = counted.source
            LEFT JOIN visible AS tos ON tos.seen = counted.target
        )
        SELECT row_kind, if(source_seen, source, '{OTHER_NODE_ID}') AS source_id, if(target_seen, target, '{OTHER_NODE_ID}') AS target_id,
            if(source_seen AND target_seen, 1, 0) AS exact, sum(n) AS item_count,
            sum(took_sum) / greatest(sum(n), 1) AS avg_latency_ms, sum(tokens_sum) AS total_tokens,
            sum(cost_sum) AS total_cost, sum(failed_sum) AS error_count, sum(priced_sum) AS known_cost_fact_count,
            sum(unpriced_sum) AS unknown_cost_fact_count, sum(traces) AS trace_count, count() AS member_count
        FROM folded GROUP BY row_kind, source_id, target_id, exact"""
        return sql, params

    def format_result(self, rows: list[Any], columns: list[str] | None = None) -> dict[str, Any]:
        found = [row if isinstance(row, dict) else dict(zip(columns or [], row, strict=False)) for row in rows]
        found.sort(key=lambda row: (-int(row["item_count"]), row["source_id"], row["target_id"]))

        def usage(row: dict[str, Any]) -> dict[str, Any]:
            cost = float(row["total_cost"] or 0)
            return {
                "avg_latency_ms": round(float(row["avg_latency_ms"] or 0), 2),
                "total_tokens": int(row["total_tokens"] or 0),
                "total_cost": round(cost, 6),
                "cost_coverage": graph_cost_coverage(subtotal=max(round(cost, 9), 0.0), known=int(row["known_cost_fact_count"] or 0), unknown=int(row["unknown_cost_fact_count"] or 0)),
                "error_count": int(row["error_count"] or 0),
            }

        def traces(row: dict[str, Any]) -> dict[str, Any]:
            """Nodes drawn as one can share a trace, so their traces cannot be
            added up."""
            if int(row["exact"]):
                return {"trace_count": int(row["trace_count"])}
            return {"trace_count": None, "trace_count_exact": False, "is_aggregate": True}

        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        path_edges: list[dict[str, Any]] = []
        omitted = 0
        for row in found:
            source, target, count = row["source_id"], row["target_id"], int(row["item_count"])
            if row["row_kind"] == "node":
                kind, _, name = source.partition(":")
                node = {"id": source, "name": name or UNNAMED_LABEL, "type": kind, "span_count": count, **usage(row), **traces(row)}
                if not int(row["exact"]):
                    omitted = int(row["member_count"])
                    node |= {"name": "Other nodes", "member_count": omitted}
                nodes.append(node)
                continue
            edge = {"source": source, "target": target, "transition_count": count, "is_self_loop": source == target, **traces(row)}
            if row["row_kind"] == "path":
                path_edges.append({**edge, "ordering_basis": ORDERING_BASIS})
            else:
                edges.append({**edge, **usage(row)})
        return {
            "nodes": nodes, "edges": edges, "path_edges": path_edges,
            "path_ordering_basis": ORDERING_BASIS, "graph_collapsed": omitted > 0,
            "graph_node_limit": MAX_VISIBLE_NODES, "omitted_node_count": omitted,
        }


AgentGraphQueryBuilderV2 = AgentGraphQueryBuilder

__all__ = ["AgentGraphQueryBuilder", "AgentGraphQueryBuilderV2"]
