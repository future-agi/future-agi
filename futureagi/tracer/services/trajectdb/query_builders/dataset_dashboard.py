"""Dataset dashboard analytics over PostgreSQL mirror tables."""
from __future__ import annotations
from typing import Any
from .dashboard_base import DashboardQueryBuilderBase

class DatasetQueryBuilder(DashboardQueryBuilderBase):
    def __init__(self, query_config:dict|None=None, **kwargs:Any)->None: super().__init__(query_config,**kwargs); self.dataset_id=str(self.config.get('dataset_id') or self.config.get('datasetId') or '')
    def build_metric_query(self, metric:dict[str,Any])->tuple[str,dict[str,Any]]:
        params=self.base_params(); params['dataset_id']=self.dataset_id; metric_name=str(metric.get('id') or metric.get('name') or 'cell_count').lower(); agg='count()'
        if metric_name in {'pass_rate','eval_pass_rate'}: agg='countIf(ifNull(value, \'\') IN (\'true\', \'1\', \'pass\')) * 100.0 / greatest(count(), 1)'
        elif metric_name in {'numeric_avg','avg','mean'}: agg='avg(ifNull(toFloat64OrNull(value),0))'
        elif metric_name in {'numeric_p95','p95'}: agg='quantileExact(0.95)(ifNull(toFloat64OrNull(value),0))'
        sql=f"SELECT {agg} AS value, count() AS cell_count FROM dataset_cells WHERE dataset_id = {{dataset_id:String}} AND ifNull(is_deleted,0) = 0"; return sql,params
    def format_results(self,metric_results:list[tuple[dict,list[dict]]],dataset_name_map:dict|None=None)->list[dict]: return [{**info,'data':rows} for info,rows in metric_results]
    def metric_info(self,metric): return super().metric_info(metric)
DatasetDashboardQueryBuilder=DatasetQueryBuilder
__all__=['DatasetQueryBuilder','DatasetDashboardQueryBuilder']
