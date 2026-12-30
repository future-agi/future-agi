"""Single TrajectDB graph dispatcher.

This module intentionally has one backend path.  It accepts the public graph
arguments used by Observe and returns plain dictionaries suitable for existing
serializers.  Every query is executed through ``TrajectDbQueryService`` and a
request-owned ``ReadDeadline``.
"""
from __future__ import annotations
from datetime import UTC, datetime
from typing import Any
from .client import TrajectDbClient
from .query_service import TrajectDbQueryService
from .query_builders import AnnotationGraphQueryBuilder, AgentGraphQueryBuilder, EvalMetricsQueryBuilder, TimeSeriesQueryBuilder, UserTimeSeriesQueryBuilder
from tracer.services.read_deadlines import ReadDeadline

GRAPH_QUERY_TIMEOUT_MS=5000

def _service(analytics: Any = None) -> TrajectDbQueryService:
    if isinstance(analytics, TrajectDbQueryService): return analytics
    if isinstance(analytics, TrajectDbClient): return TrajectDbQueryService(analytics)
    return TrajectDbQueryService()

def _run(builder, analytics, deadline):
    sql, params=builder.build(); result=_service(analytics).execute(sql,params,deadline=deadline); return result.as_dicts()

def degraded_graph_response(metric_id:str, exc:Exception, *, sample:Any=None, provenance:str|None=None)->dict[str,Any]:
    return {'metric_id':metric_id,'data':[],'query_exact':False,'query_complete':False,'query_provenance':provenance or 'degraded','error':type(exc).__name__,'sample':sample}
def format_system_metric_graph(ch_data:dict[str,list[dict[str,Any]]], metric_id:str)->dict[str,Any]: return {'metric_id':metric_id,'data':ch_data.get(metric_id,[]),'query_exact':True,'query_complete':True}
def enforce_exact_graph_data_contract(response:dict[str,Any])->dict[str,Any]: response.setdefault('query_exact',True); response.setdefault('query_complete',True); return response
def graph_payload_is_publishable(payload:dict[str,Any]|list[dict[str,Any]], *, allow_sampled:bool)->bool: return allow_sampled or bool(payload.get('query_exact',False)) if isinstance(payload,dict) else allow_sampled
def _stamp(namespace:str,payload:Any,key:str,value:Any=None):
    if isinstance(payload,dict): payload.setdefault('provenance',{})[key]=value if value is not None else namespace
    return payload
def stamp_exact_window_bounds(namespace,payload): return _stamp(namespace,payload,'window',namespace)
def stamp_eval_choice_denominator(namespace,payload): return _stamp(namespace,payload,'eval_choice_denominator',namespace)
def stamp_exact_bucket_interval(namespace,interval,payload): return _stamp(namespace,payload,'interval',interval)
def stamp_graph_observe_type(namespace,observe_type,payload): return _stamp(namespace,payload,'observe_type',observe_type)
def stamp_graph_payload_version(namespace,payload): return _stamp(namespace,payload,'payload_version',namespace)

def fetch_system_metric_graph_ch(*,analytics:Any,project_id:str,filters:list[dict],interval:str,metric_id:str,observe_type:str='trace',timeout_ms:int=GRAPH_QUERY_TIMEOUT_MS,refresh:bool=False,organization_id:str|None=None,workspace_id:str|None=None)->dict[str,Any]:
    del refresh,organization_id,workspace_id; deadline=ReadDeadline.start(timeout_ms); builder=TimeSeriesQueryBuilder(project_id,filters=filters,interval=interval); rows=_run(builder,analytics,deadline); return enforce_exact_graph_data_contract({'metric_id':metric_id,'data':builder.format_result([tuple(r.values()) for r in rows],list(rows[0]) if rows else []) if rows else [],'query_provenance':'exact_snapshot','observe_type':observe_type})
def fetch_all_system_metrics_ch(*,analytics:Any,project_id:str,filters:list[dict],interval:str,timeout_ms:int=GRAPH_QUERY_TIMEOUT_MS,refresh:bool=False,organization_id:str|None=None,workspace_id:str|None=None)->dict[str,Any]:
    return fetch_system_metric_graph_ch(analytics=analytics,project_id=project_id,filters=filters,interval=interval,metric_id='all',timeout_ms=timeout_ms,refresh=refresh,organization_id=organization_id,workspace_id=workspace_id)
def fetch_user_system_metric_graph_ch(*,analytics:Any,project_id:str,filters:list[dict],interval:str,metric_id:str,timeout_ms:int=GRAPH_QUERY_TIMEOUT_MS,refresh:bool=False,organization_id:str|None=None,workspace_id:str|None=None)->dict[str,Any]:
    del refresh,organization_id,workspace_id; builder=UserTimeSeriesQueryBuilder(project_id,filters=filters,interval=interval); rows=_run(builder,analytics,ReadDeadline.start(timeout_ms)); return {'metric_id':metric_id,'data':rows,'query_exact':True,'query_complete':True}
def fetch_agent_graph_ch(*,project_id:str,filters:list[dict],refresh:bool=False,organization_id:str|None=None,workspace_id:str|None=None,observe_type:str='trace',analytics:Any=None)->dict[str,Any]:
    del refresh,organization_id,workspace_id; builder=AgentGraphQueryBuilder(project_id,filters=filters); rows=_run(builder,analytics,ReadDeadline.start(GRAPH_QUERY_TIMEOUT_MS)); return {**builder.format_result(rows,list(rows[0]) if rows else []),'query_exact':True,'observe_type':observe_type}
def normalize_eval_graph_output_type(req_data_config:dict[str,Any])->dict[str,Any]: return {**req_data_config,'output_type':str(req_data_config.get('output_type') or 'SCORE').upper()}
def fetch_eval_graph_ch(*,analytics:Any,project_id:str,filters:list[dict],interval:str,req_data_config:dict[str,Any],observe_type:str='trace',timeout_ms:int=GRAPH_QUERY_TIMEOUT_MS,refresh:bool=False,aggregation_context:str='trace',organization_id:str|None=None,workspace_id:str|None=None)->dict[str,Any]:
    del refresh,aggregation_context,organization_id,workspace_id; cfg=normalize_eval_graph_output_type(req_data_config); builder=EvalMetricsQueryBuilder(str(cfg.get('id') or cfg.get('name') or ''),project_id,interval=interval,eval_output_type=cfg['output_type'],filters=filters); rows=_run(builder,analytics,ReadDeadline.start(timeout_ms)); return {'metric_id':cfg.get('id',''),'data':rows,'query_exact':True,'query_complete':True,'observe_type':observe_type}
def fetch_eval_chart_series_ch(**kwargs): return fetch_eval_graph_ch(**kwargs)
def fetch_annotation_graph_ch(*,analytics:Any,project_id:str,filters:list[dict],interval:str,req_data_config:dict[str,Any],observe_type:str,timeout_ms:int=GRAPH_QUERY_TIMEOUT_MS,refresh:bool=False,aggregation_context:str='trace',organization_id:str|None=None,workspace_id:str|None=None)->dict[str,Any]:
    del refresh,aggregation_context,organization_id,workspace_id; builder=AnnotationGraphQueryBuilder(project_id,annotation_id=str(req_data_config.get('id') or req_data_config.get('name') or ''),filters=filters); rows=_run(builder,analytics,ReadDeadline.start(timeout_ms)); return {'metric_id':req_data_config.get('id',''),'data':rows,'query_exact':True,'query_complete':True,'observe_type':observe_type}
__all__=[name for name in globals() if name.startswith(('fetch_','format_','degraded_','enforce_','graph_payload_','normalize_','stamp_'))]
