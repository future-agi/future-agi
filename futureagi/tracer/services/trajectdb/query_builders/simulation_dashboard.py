"""Simulation dashboard analytics over mirrored simulation calls."""
from __future__ import annotations
from typing import Any
from .dashboard_base import DashboardQueryBuilderBase
class SimulationQueryBuilder(DashboardQueryBuilderBase):
    def build_metric_query(self,metric:dict[str,Any])->tuple[str,dict[str,Any]]:
        params=self.base_params(); params['project_id']=self.project_id or ''; name=str(metric.get('id') or metric.get('name') or 'call_count').lower(); value='count()'
        if name in {'pass_rate','success_rate'}: value="countIf(ifNull(JSONExtractString(payload, 'status'),'') IN ('passed','success','ok')) * 100.0 / greatest(count(),1)"
        elif name in {'latency','duration'}: value="avg(ifNull(JSONExtractFloat(payload, 'duration_ms'),0))"
        sql=f"SELECT {value} AS value, count() AS call_count FROM simulate_calls WHERE ifNull(is_deleted,0)=0"; return sql,params
    def build_all_queries(self): return [(self.build_metric_query(m)[0],self.build_metric_query(m)[1],self.metric_info(m)) for m in self.metrics]
    def format_results(self,metric_results): return [{**i,'data':rows} for i,rows in metric_results]
SimulationDashboardQueryBuilder=SimulationQueryBuilder
__all__=['SimulationQueryBuilder','SimulationDashboardQueryBuilder']
