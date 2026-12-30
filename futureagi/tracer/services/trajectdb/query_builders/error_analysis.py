"""Error analysis summaries over native span status fields."""
from __future__ import annotations
from typing import Any
from .base import BaseQueryBuilder
from .dashboard_base import bucket_sql
from .filters import span_filters

class ErrorAnalysisQueryBuilder(BaseQueryBuilder):
    def __init__(self, project_id: str, filters: list[dict[str,Any]]|None=None, **kwargs:Any)->None: super().__init__(project_id,filters=filters,**kwargs)
    def build(self)->tuple[str,dict[str,Any]]:
        params = dict(self.params)
        where = f"{self.span_scope(params)} AND status IN ('ERROR', 'error') AND ({span_filters(self.filters, params)})"
        return f"SELECT {bucket_sql('day')} AS time_bucket, name AS error_name, count() AS error_count, uniqExact(trace_id) AS trace_count FROM spans WHERE {where} GROUP BY time_bucket, error_name ORDER BY time_bucket, error_name", params
    def format_time_series_result(self,rows:list[tuple],columns:list[str])->list[dict[str,Any]]: return [dict(zip(columns,r,strict=False)) for r in rows]
    def format_breakdown_result(self,rows:list[tuple],columns:list[str])->list[dict[str,Any]]: return self.format_time_series_result(rows,columns)
    def format_summary_result(self,rows:list[tuple],columns:list[str])->dict[str,Any]: return (self.format_time_series_result(rows,columns) or [{}])[0]
__all__=['ErrorAnalysisQueryBuilder']
