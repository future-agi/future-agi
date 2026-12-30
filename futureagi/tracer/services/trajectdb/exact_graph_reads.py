"""Exact graph read helpers backed by TrajectDB builders."""
from __future__ import annotations
from datetime import UTC, datetime, timedelta
from typing import Any
from tracer.services.read_deadlines import ReadDeadline
from .graph_dispatch import GRAPH_QUERY_TIMEOUT_MS, AnnotationLabelNotAvailableError, fetch_agent_graph_ch, fetch_annotation_graph_ch, fetch_eval_graph_ch, fetch_system_metric_graph_ch, fetch_user_system_metric_graph_ch
class ExactGraphReadError(RuntimeError): pass
def output_bucket_partitions(start_date:datetime,end_date:datetime,interval:str,*,max_buckets:int=1000):
    if end_date<=start_date: return []
    step={'minute':timedelta(minutes=1),'hour':timedelta(hours=1),'day':timedelta(days=1),'week':timedelta(days=7)}.get(interval,timedelta(days=1)); out=[]; cur=start_date.astimezone(UTC)
    while cur<end_date and len(out)<max_buckets: out.append(cur); cur+=step
    return out
def _budget_ms(deadline:ReadDeadline|None,timeout_ms:int|None)->int:
    """The caller's limit, the sooner of the two when it gives both. Only a
    read without one gets the interactive default: the background worker has
    minutes and has to say so."""
    if deadline is not None: return deadline.remaining_ms(timeout_ms)
    return GRAPH_QUERY_TIMEOUT_MS if timeout_ms is None else int(timeout_ms)

def read_exact_system_graph(*,analytics:Any,project_id:str,filters:list[dict],interval:str,metric_id:str,observe_type:str,deadline:ReadDeadline|None=None,timeout_ms:int|None=None):
    return fetch_system_metric_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,metric_id=metric_id,observe_type=observe_type,timeout_ms=_budget_ms(deadline,timeout_ms))
def read_exact_agent_graph(*,analytics:Any,project_id:str,filters:list[dict],observe_type:str='trace',deadline:ReadDeadline|None=None,timeout_ms:int|None=None):
    return fetch_agent_graph_ch(analytics=analytics,project_id=project_id,filters=filters,observe_type=observe_type,timeout_ms=_budget_ms(deadline,timeout_ms))
def read_exact_all_system_metrics(*,analytics:Any,project_id:str,filters:list[dict],interval:str,deadline:ReadDeadline|None=None,timeout_ms:int|None=None):
    return fetch_system_metric_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,metric_id='all',timeout_ms=_budget_ms(deadline,timeout_ms))
def read_exact_eval_graph(*,analytics:Any,project_id:str,filters:list[dict],interval:str,req_data_config:dict,observe_type:str,all_series:bool=False,aggregation_context:str='trace',deadline:ReadDeadline|None=None,timeout_ms:int|None=None):
    del all_series
    return fetch_eval_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,req_data_config=req_data_config,observe_type=observe_type,aggregation_context=aggregation_context,timeout_ms=_budget_ms(deadline,timeout_ms))
def read_exact_annotation_graph(*,analytics:Any,project_id:str,filters:list[dict],interval:str,req_data_config:dict,observe_type:str,aggregation_context:str='trace',deadline:ReadDeadline|None=None,timeout_ms:int|None=None):
    return fetch_annotation_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,req_data_config=req_data_config,observe_type=observe_type,aggregation_context=aggregation_context,timeout_ms=_budget_ms(deadline,timeout_ms))
def read_exact_user_system_graph(*,analytics:Any,project_id:str,filters:list[dict],interval:str,metric_id:str,deadline:ReadDeadline|None=None,timeout_ms:int|None=None):
    return fetch_user_system_metric_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,metric_id=metric_id,timeout_ms=_budget_ms(deadline,timeout_ms))
def read_exact_session_system_graph(*,analytics:Any,project_id:str,filters:list[dict],interval:str,metric_id:str,wall_ms:int|None=None,deadline:ReadDeadline|None=None,timeout_ms:int|None=None):
    """The sessions' own metric, as the Sessions page draws it."""
    from .session_graph import fetch_session_graph_ch
    limit=_budget_ms(deadline,wall_ms if timeout_ms is None else timeout_ms)
    return fetch_session_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,req_data_config={'type':'SYSTEM_METRIC','id':metric_id},wall_deadline_ms=limit)
def session_system_graph_needs_member_usage(metric_id:str|None,filters:list[dict])->bool: return str(metric_id or '').lower() in {'cost','tokens','total_cost','total_tokens'}
def session_graph_reads_lean_roots(*,project_id:str,filters:list[dict]): return {'project_id':project_id,'filters':filters}
def session_graph_root_estimate_sql(*,project_id:str,filters:list[dict]): del filters; return 'SELECT count() AS root_count FROM spans WHERE project_id = {project_id:String}', {'project_id':project_id}
def compile_user_membership_leaf(item:dict[str,Any],*,project_id:str,namespace:str): del namespace; return 'user_id = {user_id:String}', {'project_id':project_id,'user_id':item.get('filter_value','')}
__all__=[name for name in globals() if name.startswith(('read_','output_','compile_','session_')) or name.endswith('Error')]
