"""Session graph dispatch over native TrajectDB spans."""
from __future__ import annotations
from typing import Any
from .query_builders import SessionTimeSeriesQueryBuilder
from .client import TrajectDbClient
from .query_service import TrajectDbQueryService
from tracer.services.read_deadlines import ReadDeadline
SESSION_GRAPH_WALL_DEADLINE_MS=5000
def session_graph_metric_id(metric_id:str)->str: return {'latency_ms':'latency','duration':'duration','sessions':'session_count'}.get(str(metric_id),str(metric_id))
def session_latency_may_inline(*,analytics:Any,project_id:str,filters:list[dict[str,Any]])->bool: del analytics,project_id,filters; return True
def fetch_session_graph_ch(*,analytics:Any,project_id:str,filters:list[dict[str,Any]],interval:str,req_data_config:dict[str,Any],wall_deadline_ms:int=SESSION_GRAPH_WALL_DEADLINE_MS,refresh:bool=False,organization_id:str|None=None,workspace_id:str|None=None)->dict[str,Any]:
    del refresh,organization_id,workspace_id; b=SessionTimeSeriesQueryBuilder(project_id,filters=filters,interval=interval); sql,p=b.build(); service=analytics if isinstance(analytics,TrajectDbQueryService) else TrajectDbQueryService(analytics if isinstance(analytics,TrajectDbClient) else None); rows=service.execute(sql,p,deadline=ReadDeadline.start(wall_deadline_ms)).as_dicts(); return {'metric_id':session_graph_metric_id(req_data_config.get('id') or req_data_config.get('metric_id') or 'session_count'),'data':rows,'query_exact':True,'query_complete':True}
__all__=['fetch_session_graph_ch','session_graph_metric_id','session_latency_may_inline']
