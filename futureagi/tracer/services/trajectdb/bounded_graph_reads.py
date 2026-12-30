"""Bounded graph candidate reads for finite request windows."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any
from .client import TrajectDbClient
from .query_service import TrajectDbQueryService
from .query_builders import TimeSeriesQueryBuilder
from tracer.services.read_deadlines import ReadDeadline
GRAPH_CANDIDATE_DEADLINE_MS=1500
GRAPH_CANDIDATE_LIMIT=10000
GRAPH_MAX_POINTS=1000
class BoundedGraphReadError(RuntimeError): pass
@dataclass(frozen=True)
class GraphCandidateSample:
    rows:list[dict[str,Any]]
    truncated:bool=False
    metadata:dict[str,Any]|None=None
    def __iter__(self): return iter(self.rows)
    def __len__(self): return len(self.rows)

def read_graph_candidates(*,analytics:Any,project_id:str,filters:list[dict[str,Any]],observe_type:str,deadline_ms:int=GRAPH_CANDIDATE_DEADLINE_MS,allow_time_only_seed:bool=False)->GraphCandidateSample:
    del observe_type,allow_time_only_seed
    service=analytics if isinstance(analytics,TrajectDbQueryService) else TrajectDbQueryService(analytics if isinstance(analytics,TrajectDbClient) else None); b=TimeSeriesQueryBuilder(project_id,filters=filters); sql,p=b.build(); result=service.execute(sql,p,deadline=ReadDeadline.start(deadline_ms)); rows=result.as_dicts(); return GraphCandidateSample(rows[:GRAPH_CANDIDATE_LIMIT],len(rows)>GRAPH_CANDIDATE_LIMIT,{'query_exact':len(rows)<=GRAPH_CANDIDATE_LIMIT})
def aggregate_system_candidate_graph(sample:GraphCandidateSample,*,metric_id:str,interval:str)->dict[str,Any]: return {'metric_id':metric_id,'interval':interval,'data':sample.rows,'query_exact':not sample.truncated,'query_complete':not sample.truncated}
__all__=['BoundedGraphReadError','GraphCandidateSample','aggregate_system_candidate_graph','read_graph_candidates']
