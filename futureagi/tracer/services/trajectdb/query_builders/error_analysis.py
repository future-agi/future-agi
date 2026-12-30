"""Error analysis summaries over native span status fields."""
from __future__ import annotations
from typing import Any
from .base import BaseQueryBuilder
from .dashboard_base import bucket_sql
from .filters import TrajectDbFilterCompiler

class ErrorAnalysisQueryBuilder(BaseQueryBuilder):
    def __init__(self, project_id: str, filters: list[dict[str,Any]]|None=None, **kwargs:Any)->None: super().__init__(project_id,filters=filters,**kwargs)
    def build(self)->tuple[str,dict[str,Any]]:
        params=dict(self.params); params.update(start_ns=int(self.start_date.timestamp()*1e9),end_ns=int(self.end_date.timestamp()*1e9)); comp=TrajectDbFilterCompiler(alias='s'); extra,p=comp.compile(self.filters); params.update(p)
        where=f"{self.project_where('s')} AND s.start_ns >= {{start_ns:Int64}} AND s.start_ns < {{end_ns:Int64}} AND (s.status = 'ERROR' OR s.status = 'error')"; where += f" AND ({extra})" if extra!='1 = 1' else ''
        sql=f"SELECT {bucket_sql('day','s.start_ns')} AS time_bucket, s.name AS error_name, count() AS error_count, uniqExact(s.trace_id) AS trace_count FROM spans AS s WHERE {where} GROUP BY time_bucket, error_name ORDER BY time_bucket, error_name"; return sql,params
    def format_time_series_result(self,rows:list[tuple],columns:list[str])->list[dict[str,Any]]: return [dict(zip(columns,r,strict=False)) for r in rows]
    def format_breakdown_result(self,rows:list[tuple],columns:list[str])->list[dict[str,Any]]: return self.format_time_series_result(rows,columns)
    def format_summary_result(self,rows:list[tuple],columns:list[str])->dict[str,Any]: return (self.format_time_series_result(rows,columns) or [{}])[0]
__all__=['ErrorAnalysisQueryBuilder']
