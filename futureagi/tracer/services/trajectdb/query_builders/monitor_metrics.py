"""Monitor metric statements with native TrajectDB aggregates."""
from __future__ import annotations
from datetime import datetime
from typing import Any
from .base import BaseQueryBuilder
from .dashboard_base import bucket_sql

class MonitorMetricsQueryBuilder(BaseQueryBuilder):
    def __init__(self, project_id:str, filters:dict|None=None, eval_config_id:str|None=None, eval_output_type:str|None=None, threshold_metric_value:str|None=None, provider_error_free:bool=False, **kwargs:Any)->None:
        raw = filters if isinstance(filters,list) else []
        super().__init__(project_id,filters=raw,**kwargs); self.raw_filters=filters or {}; self.eval_config_id=eval_config_id; self.eval_output_type=eval_output_type; self.threshold_metric_value=threshold_metric_value; self.provider_error_free=provider_error_free
    def build(self)->tuple[str,dict[str,Any]]: raise NotImplementedError('Use build_metric_value_query or build_time_series_query')
    def _where(self, params:dict[str,Any], start:datetime, end:datetime)->str:
        params.update(start_ns=int(start.timestamp()*1e9),end_ns=int(end.timestamp()*1e9)); where=f"{self.project_where('s')} AND s.start_ns >= {{start_ns:Int64}} AND s.start_ns < {{end_ns:Int64}}"; obs=self.raw_filters.get('observation_type') if isinstance(self.raw_filters,dict) else None
        if obs: params['monitor_observation_type']=tuple(obs) if isinstance(obs,list) else str(obs); where += ' AND s.kind IN {monitor_observation_type:Array(String)}' if isinstance(obs,list) else ' AND s.kind = {monitor_observation_type:String}'
        return where
    def build_metric_value_query(self, metric_type:str, start_time:datetime, end_time:datetime)->tuple[str,dict[str,Any]]:
        params=dict(self.params); where=self._where(params,start_time,end_time); metric=str(metric_type).upper(); value="count()"
        if 'LATENCY' in metric: value='avg(ifNull(s.duration_ms,0))'
        elif 'ERROR' in metric: value="countIf(s.status = 'ERROR' OR s.status = 'error') * 100.0 / greatest(count(),1)"
        elif 'TOKEN' in metric: value='sum(ifNull(s.total_tokens,0))'
        elif 'COST' in metric: value='sumKahan(ifNull(s.cost_usd,0))'
        elif 'EVALUATION' in metric: return self._eval_value(params,start_time,end_time)
        return f'SELECT {value} AS value FROM spans AS s WHERE {where}',params
    def _eval_value(self,params:dict[str,Any],start:datetime,end:datetime)->tuple[str,dict[str,Any]]:
        params.update(start_ns=int(start.timestamp()*1e9),end_ns=int(end.timestamp()*1e9),eval_name=self.eval_config_id or ''); project='q.project_id = {project_id:String}' if len(self.project_ids)<=1 else 'q.project_id IN {project_ids:Array(String)}'; return f"SELECT avg(ifNull(q.value_num,0)) AS value FROM scores AS q WHERE {project} AND q.name = {{eval_name:String}} AND q.created_ns >= {{start_ns:Int64}} AND q.created_ns < {{end_ns:Int64}}",params
    def build_historical_stats_query(self,metric_type:str,start_time:datetime,end_time:datetime,interval_kind:str|None=None,bucket_seconds:int|None=None)->tuple[str,dict[str,Any]]:
        return self.build_time_series_query(metric_type,start_time,end_time,bucket_seconds or 3600)
    def build_time_series_query(self,metric_type:str,start_time:datetime,end_time:datetime,frequency_seconds:int,*,null_on_no_spend:bool=False)->tuple[str,dict[str,Any]]:
        params=dict(self.params); where=self._where(params,start_time,end_time); interval='hour' if frequency_seconds>=3600 else 'minute'; value=self.build_metric_value_query(metric_type,start_time,end_time)[0].split('SELECT ',1)[1].split(' AS value',1)[0]; null='nullIf' if null_on_no_spend else ''
        sql=f"SELECT {bucket_sql(interval,'s.start_ns')} AS time_bucket, {value} AS value FROM spans AS s WHERE {where} GROUP BY time_bucket ORDER BY time_bucket"; return sql,params
MonitorMetricsQueryBuilderV2=MonitorMetricsQueryBuilder
__all__=['MonitorMetricsQueryBuilder','MonitorMetricsQueryBuilderV2']
