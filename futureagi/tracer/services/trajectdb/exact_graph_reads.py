"""Exact graph read helpers backed by TrajectDB builders."""
from __future__ import annotations
from datetime import UTC, datetime, timedelta
from typing import Any
from .graph_dispatch import fetch_agent_graph_ch, fetch_annotation_graph_ch, fetch_eval_graph_ch, fetch_system_metric_graph_ch, fetch_user_system_metric_graph_ch
class ExactGraphReadError(RuntimeError): pass
class AnnotationLabelNotAvailableError(ExactGraphReadError): pass
def output_bucket_partitions(start_date:datetime,end_date:datetime,interval:str,*,max_buckets:int=1000):
    if end_date<=start_date: return []
    step={'minute':timedelta(minutes=1),'hour':timedelta(hours=1),'day':timedelta(days=1),'week':timedelta(days=7)}.get(interval,timedelta(days=1)); out=[]; cur=start_date.astimezone(UTC)
    while cur<end_date and len(out)<max_buckets: out.append(cur); cur+=step
    return out
def read_exact_system_graph(*,analytics:Any,project_id:str,filters:list[dict],interval:str,metric_id:str,observe_type:str): return fetch_system_metric_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,metric_id=metric_id,observe_type=observe_type)
def read_exact_agent_graph(*,analytics:Any,project_id:str,filters:list[dict],observe_type:str='trace'): return fetch_agent_graph_ch(analytics=analytics,project_id=project_id,filters=filters,observe_type=observe_type)
def read_exact_all_system_metrics(*,analytics:Any,project_id:str,filters:list[dict],interval:str): return fetch_system_metric_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,metric_id='all')
def read_exact_eval_graph(*,analytics:Any,project_id:str,filters:list[dict],interval:str,req_data_config:dict,observe_type:str,all_series:bool=False,aggregation_context:str='trace'): return fetch_eval_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,req_data_config=req_data_config,observe_type=observe_type,aggregation_context=aggregation_context)
def read_exact_annotation_graph(*,analytics:Any,project_id:str,filters:list[dict],interval:str,req_data_config:dict,observe_type:str,aggregation_context:str='trace'): return fetch_annotation_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,req_data_config=req_data_config,observe_type=observe_type,aggregation_context=aggregation_context)
def read_exact_user_system_graph(*,analytics:Any,project_id:str,filters:list[dict],interval:str,metric_id:str): return fetch_user_system_metric_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,metric_id=metric_id)
def read_exact_session_system_graph(*,analytics:Any,project_id:str,filters:list[dict],interval:str,metric_id:str,wall_ms:int|None=None): return read_exact_system_graph(analytics=analytics,project_id=project_id,filters=filters,interval=interval,metric_id=metric_id,observe_type='session')
def session_system_graph_needs_member_usage(metric_id:str|None,filters:list[dict])->bool: return str(metric_id or '').lower() in {'cost','tokens','total_cost','total_tokens'}
def session_graph_reads_lean_roots(*,project_id:str,filters:list[dict]): return {'project_id':project_id,'filters':filters}
def session_graph_root_estimate_sql(*,project_id:str,filters:list[dict]): del filters; return 'SELECT count() AS root_count FROM spans WHERE project_id = {project_id:String}', {'project_id':project_id}
def compile_user_membership_leaf(item:dict[str,Any],*,project_id:str,namespace:str): del namespace; return 'user_id = {user_id:String}', {'project_id':project_id,'user_id':item.get('filter_value','')}
__all__=[name for name in globals() if name.startswith(('read_','output_','compile_','session_')) or name.endswith('Error')]
