"""Observe agent graph read on native spans."""
from __future__ import annotations
from typing import Any
from .base import BaseQueryBuilder
from .filters import TrajectDbFilterCompiler

class AgentGraphQueryBuilder(BaseQueryBuilder):
    def __init__(self, project_id: str, filters: list[dict[str, Any]] | None = None, **kwargs: Any) -> None:
        super().__init__(project_id, filters=filters, **kwargs)
    def build(self) -> tuple[str, dict[str, Any]]:
        params=dict(self.params); params.update(start_ns=int(self.start_date.timestamp()*1e9), end_ns=int(self.end_date.timestamp()*1e9))
        compiler=TrajectDbFilterCompiler(alias='s'); extra,p=compiler.compile(self.filters); params.update(p)
        where=f"{self.project_where('s')} AND s.start_ns >= {{start_ns:Int64}} AND s.start_ns < {{end_ns:Int64}}"
        if extra!='1 = 1': where += f" AND ({extra})"
        sql=f"""WITH nodes AS (SELECT s.span_id AS node_id, ifNull(s.parent_span_id, '') AS parent_node_id,
          s.name AS name, ifNull(s.kind, '') AS kind, count() AS span_count,
          avg(ifNull(s.duration_ms,0)) AS avg_latency, quantileExact(0.95)(ifNull(s.duration_ms,0)) AS p95_latency,
          sumKahan(ifNull(s.cost_usd,0)) AS total_cost, sum(ifNull(s.total_tokens,0)) AS total_tokens,
          countIf(s.status = 'ERROR' OR s.status = 'error') AS error_count
          FROM spans AS s WHERE {where} GROUP BY node_id, parent_node_id, name, kind)
        SELECT node_id, parent_node_id, name, kind, span_count, avg_latency, p95_latency,
          total_cost, total_tokens, error_count FROM nodes ORDER BY parent_node_id, node_id"""
        return sql,params
    def build_node_metrics(self) -> tuple[str, dict[str, Any]]: return self.build()
    def format_result(self, rows:list[Any], columns:list[str]|None=None)->dict[str,Any]:
        columns=columns or []; vals=[r if isinstance(r,dict) else dict(zip(columns,r,strict=False)) for r in rows]; nodes=[]; edges=[]
        for row in vals:
            nodes.append(row)
            parent=row.get('parent_node_id')
            if parent: edges.append({'source':parent,'target':row.get('node_id')})
        return {'nodes':nodes,'edges':edges}

AgentGraphQueryBuilderV2=AgentGraphQueryBuilder
__all__=['AgentGraphQueryBuilder','AgentGraphQueryBuilderV2']
