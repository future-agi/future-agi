"""Evaluation metric time series from native score rows."""
from __future__ import annotations
from datetime import UTC, datetime, timedelta
from typing import Any
from .base import BaseQueryBuilder
from .dashboard_base import bucket_sql

SCORE='SCORE'; PASS_FAIL='PASS_FAIL'; CHOICES='CHOICES'
def normalize_eval_output_type(value: Any) -> str: return str(value or SCORE).upper().replace('-','_')
def selected_pass_fail_value(value: Any) -> bool: return bool(value)

class EvalMetricsRawQueryBuilder(BaseQueryBuilder):
    def __init__(self, custom_eval_config_id:str, project_id:str, start_date:datetime|None=None, end_date:datetime|None=None, interval:str='hour', eval_output_type:str=SCORE, eval_name:str='', choices:list[str]|None=None, use_preaggregated:bool=False, filters:list[dict]|None=None, pass_fail_value:bool=True, **kwargs:Any)->None:
        super().__init__(project_id,filters=filters,**kwargs); self.custom_eval_config_id=custom_eval_config_id; self.start_date=start_date or datetime.now(UTC)-timedelta(days=7); self.end_date=end_date or datetime.now(UTC); self.interval=interval; self.eval_output_type=normalize_eval_output_type(eval_output_type); self.eval_name=eval_name; self.choices=choices or []; self.pass_fail_value=pass_fail_value
    def build(self)->tuple[str,dict[str,Any]]:
        params=dict(self.params); params.update(score_name=self.custom_eval_config_id,start_ns=int(self.start_date.timestamp()*1e9),end_ns=int(self.end_date.timestamp()*1e9)); project='q.project_id = {project_id:String}' if not self.project_ids or len(self.project_ids)==1 else 'q.project_id IN {project_ids:Array(String)}'; bucket=bucket_sql(self.interval,'q.created_ns');
        if self.eval_output_type in {PASS_FAIL,'PASSFAIL'}: value=f"if(q.pass = {1 if self.pass_fail_value else 0}, 100.0, 0.0)"
        elif self.eval_output_type==CHOICES: value="ifNull(q.value_cat, '')"
        else: value="q.value_num"
        sql=f"SELECT {bucket} AS time_bucket, {value} AS value, count() AS sample_count FROM scores AS q WHERE {project} AND q.created_ns >= {{start_ns:Int64}} AND q.created_ns < {{end_ns:Int64}} AND ({{score_name:String}} = '' OR q.name = {{score_name:String}}) GROUP BY time_bucket, value ORDER BY time_bucket, value"; return sql,params
    def format_result(self,rows:list[tuple],columns:list[str])->dict[str,Any]|list[dict[str,Any]]: return [dict(zip(columns,r,strict=False)) for r in rows] if self.eval_output_type==CHOICES else {'name':self.eval_name,'id':self.custom_eval_config_id,'data':[dict(zip(columns,r,strict=False)) for r in rows]}

class EvalMetricsQueryBuilder(EvalMetricsRawQueryBuilder): pass
EvalMetricsQueryBuilderV2=EvalMetricsQueryBuilder
__all__=['CHOICES','PASS_FAIL','SCORE','EvalMetricsRawQueryBuilder','EvalMetricsQueryBuilder','EvalMetricsQueryBuilderV2','normalize_eval_output_type','selected_pass_fail_value']
