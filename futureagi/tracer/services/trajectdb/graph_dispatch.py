"""Single TrajectDB graph dispatcher.

This module intentionally has one backend path.  It accepts the public graph
arguments used by Observe and returns plain dictionaries suitable for existing
serializers.  Every query is executed through ``TrajectDbQueryService`` and a
request-owned ``ReadDeadline``.
"""
from __future__ import annotations
from typing import Any
from uuid import UUID
from .client import TrajectDbClient
from .errors import is_read_budget_error
from .query_service import TrajectDbQueryService
from .skill_replay_errors import is_skill_replay_overflow
from .query_builders.base import BaseQueryBuilder
from .query_builders.eval_metrics import normalize_eval_output_type, selected_pass_fail_value
from .query_builders import AnnotationGraphQueryBuilder, AgentGraphQueryBuilder, UserTimeSeriesQueryBuilder
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.read_deadlines.graph_metric_statistic import with_metric_statistic

GRAPH_QUERY_TIMEOUT_MS=5000
# What ``graph_payload_is_publishable`` asks of a series.
_COMPLETE={'query_exact':True,'query_status':'complete','query_complete':True,'query_sampled':False}
_DEGRADED={'query_exact':False,'query_status':'degraded','query_complete':False,'query_sampled':False}

class AnnotationLabelNotAvailableError(ValueError):
    """The annotation label is invalid, deleted, or not one of the project's."""

# The type of a label owns how its values are drawn; the request does not.
_LABEL_OUTPUT={'thumbs_up_down':'bool','numeric':'float','star':'float','categorical':'str_list','text':'text'}

def annotation_label_of_project(project_id:str,label_id:Any)->Any:
    """The live label with this id that the project has or has scores of."""
    from django.core.exceptions import ObjectDoesNotExist, ValidationError
    from tracer.utils.helper import get_annotation_labels_for_project
    try:
        label_id=UUID(str(label_id or ''))
        return get_annotation_labels_for_project(project_id).get(id=label_id)
    except (ObjectDoesNotExist,ValidationError,ValueError) as exc:
        raise AnnotationLabelNotAvailableError('Annotation label is not available for this project') from exc

def _service(analytics: Any = None) -> TrajectDbQueryService:
    if isinstance(analytics, TrajectDbQueryService): return analytics
    if isinstance(analytics, TrajectDbClient): return TrajectDbQueryService(analytics)
    return TrajectDbQueryService()

def _execute(analytics, sql, params, deadline):
    """Rows within the deadline. The client's own default is shorter than a
    background read may take, so the limit is given as both."""
    return _service(analytics).execute(sql,params,deadline=deadline,timeout_ms=deadline.remaining_ms()).as_dicts()

def _run(builder, analytics, deadline):
    return _execute(analytics,*builder.build(),deadline)

def degraded_graph_response(metric_id:str, exc:Exception, *, sample:Any=None, provenance:str|None=None)->dict[str,Any]:
    return {'metric_name':metric_id,'data':[],**_DEGRADED,'query_error_code':'read_budget_exceeded' if _is_too_large(exc) else 'query_failed','query_provenance':provenance or 'degraded','error':type(exc).__name__,'sample':sample}
def _is_too_large(exc:BaseException)->bool:
    """Whether a read was refused for its size or ran out of its budget: a
    narrower one can succeed. A skill filter over too many loads is such one."""
    return is_read_budget_error(exc) or is_skill_replay_overflow(exc)
def format_system_metric_graph(ch_data:dict[str,Any], metric_id:str)->dict[str,Any]:
    """One chart out of the bundle, as ``{timestamp, value, primary_traffic}``
    points. A metric the bundle does not have is drawn as latency."""
    metric=str(metric_id or 'latency').strip().lower(); chart=metric if isinstance(ch_data.get(metric),list) else 'latency'
    traffic={point['timestamp']:point.get('traffic',point.get('value',0)) for point in ch_data.get('traffic',[])}
    points=[{'timestamp':point['timestamp'],'value':point['traffic'] if chart=='traffic' and 'traffic' in point else point.get('value'),'primary_traffic':traffic.get(point['timestamp'],0),
             **({'cost_coverage':point['cost_coverage']} if 'cost_coverage' in point else {})} for point in ch_data.get(chart,[])]
    return {'metric_name':metric_id,'data':points}
def enforce_exact_graph_data_contract(response:dict[str,Any])->dict[str,Any]:
    """Every read here is one exact statement, so what does not say otherwise is complete."""
    for key,value in _COMPLETE.items(): response.setdefault(key,value)
    return response
def graph_payload_is_publishable(payload:dict[str,Any]|list[dict[str,Any]], *, allow_sampled:bool)->bool:
    """Accept only complete or explicitly pending graph series.

    ``allow_sampled`` stays in the signature and is ignored: public graph
    endpoints publish no sampled points.
    """
    del allow_sampled
    for item in payload if isinstance(payload,list) else [payload]:
        if not isinstance(item,dict): return False
        status, complete = item.get('query_status'), item.get('query_complete')
        if status == 'pending':
            if complete is not False or item.get('query_sampled') is not False or item.get('query_refreshing') is not True or item.get('data'): return False
        elif status != 'complete' or complete is not True or item.get('query_sampled') is not False or item.get('error'): return False
    return True
def _stamp(namespace:str,payload:Any,key:str,value:Any=None):
    if isinstance(payload,dict): payload.setdefault('provenance',{})[key]=value if value is not None else namespace
    return payload
def stamp_exact_window_bounds(namespace,payload): return _stamp(namespace,payload,'window',namespace)
def stamp_eval_choice_denominator(namespace,payload): return _stamp(namespace,payload,'eval_choice_denominator',namespace)
def stamp_exact_bucket_interval(namespace,interval,payload): return _stamp(namespace,payload,'interval',interval)
def stamp_graph_observe_type(namespace,observe_type,payload): return _stamp(namespace,payload,'observe_type',observe_type)
def stamp_graph_payload_version(namespace,payload): return _stamp(namespace,payload,'payload_version',namespace)

def _label_ids(project_id:str,filters:list[dict])->list[str]|None:
    from tracer.utils.graphs_optimized import _annotation_label_ids
    return _annotation_label_ids(project_id,filters)
def expand_topic(project_id:str,filters:list[dict]|None)->list[dict]:
    """The filters with a chosen Insights topic as the ids of its sessions (or
    traces). A topic with more than a chart reads raises ``TopicTooLarge``."""
    from tracer.services.topics.observe_filter import holds_topic, refuse_too_large, with_topic_units
    filters=list(filters or [])
    if not holds_topic(filters): return filters
    refuse_too_large(str(project_id),filters)
    return with_topic_units(str(project_id),filters)
def _of_traces(analytics,project_id,filters,deadline)->list[dict]:
    """``expand_topic`` for charts whose filters are read from spans: a merged
    session is then named by every id its spans carry. The caller has done so
    for its own filters, but could not for a topic's."""
    from .trace_session_dict_reader import resolve_session_filter_values
    expanded=expand_topic(project_id,filters)
    if expanded==list(filters or []): return expanded
    return resolve_session_filter_values(expanded,project_ids=[str(project_id)],analytics=_service(analytics),deadline=deadline)
def _charts(analytics,project_id,filters,interval,timeout_ms,**grid):
    """The reader of the charts beside a list. It needs the app's models."""
    from .query_builders.graph_charts import GridChartReader
    deadline=ReadDeadline.start(timeout_ms)
    filters=_of_traces(analytics,project_id,filters,deadline) if grid.get('context','trace')=='trace' else expand_topic(project_id,filters)
    return GridChartReader(str(project_id),filters,interval,annotation_label_ids=_label_ids(project_id,filters),service=_Timed(_service(analytics)),deadline=deadline,**grid)
class _Timed:
    """A service that gives a read all of its deadline, not the client's default."""
    def __init__(self,service): self._inner=service
    def execute(self,sql,params=None,*,deadline=None,timeout_ms=None,**options):
        if deadline is not None: timeout_ms=deadline.remaining_ms(timeout_ms)
        return self._inner.execute(sql,params,deadline=deadline,timeout_ms=timeout_ms,**options)
    def __getattr__(self,name): return getattr(self._inner,name)
def _evidence(charts:dict[str,Any])->dict[str,Any]: return {key:value for key,value in charts.items() if key.startswith('query_')}

def fetch_system_metric_graph_ch(*,analytics:Any,project_id:str,filters:list[dict],interval:str,metric_id:str,observe_type:str='trace',timeout_ms:int=GRAPH_QUERY_TIMEOUT_MS,refresh:bool=False,organization_id:str|None=None,workspace_id:str|None=None)->dict[str,Any]:
    """One system metric over the spans of the listed traces, the listed spans or
    the listed calls. The bars count traces, spans or calls."""
    del refresh,organization_id,workspace_id
    reader=_charts(analytics,project_id,filters,interval,timeout_ms,grain=observe_type); charts=reader.system_metrics()
    if metric_id in {'time_to_first_token','agent_talk_percentage'}: charts[metric_id]=reader.derived_metric(metric_id)
    return with_metric_statistic({**format_system_metric_graph(charts,metric_id),**_evidence(charts)},'trace',metric_id)
def fetch_all_system_metrics_ch(*,analytics:Any,project_id:str,filters:list[dict],interval:str,timeout_ms:int=GRAPH_QUERY_TIMEOUT_MS,refresh:bool=False,organization_id:str|None=None,workspace_id:str|None=None)->dict[str,Any]:
    """Every system metric's points by its name. A read that is too large gives
    empty charts that say so (``query_*``); any other failure raises."""
    del refresh,organization_id,workspace_id
    try: return _charts(analytics,project_id,filters,interval,timeout_ms).system_metrics()
    except Exception as exc:
        if not _is_too_large(exc): raise
        return {'latency':[],'tokens':[],'cost':[],'traffic':[],**_evidence(degraded_graph_response('',exc))}
def fetch_user_system_metric_graph_ch(*,analytics:Any,project_id:str,filters:list[dict],interval:str,metric_id:str,timeout_ms:int=GRAPH_QUERY_TIMEOUT_MS,refresh:bool=False,organization_id:str|None=None,workspace_id:str|None=None)->dict[str,Any]:
    """One metric of the users that the Users list shows for the filters."""
    del refresh,workspace_id; deadline=ReadDeadline.start(timeout_ms); filters=expand_topic(project_id,filters)
    users=None
    if any(not BaseQueryBuilder.is_datetime_filter(item) for item in filters):
        from .query_builders.graph_charts import matching_owners
        users=matching_owners('user',str(project_id),filters,organization_id)
    builder=UserTimeSeriesQueryBuilder(project_id,filters=filters,interval=interval,users=users); rows=_run(builder,analytics,deadline)
    charts=builder.format_result(rows,list(rows[0]) if rows else [])
    chart=metric_id if metric_id in charts else 'active_users'
    graph=format_system_metric_graph({'traffic':charts['traffic'],chart:charts[chart]},chart)
    return with_metric_statistic({**graph,'metric_name':metric_id,**_COMPLETE,'query_provenance':'exact_snapshot','query_count':1,'query_rows_returned':len(rows)},'users',metric_id)
def fetch_agent_graph_ch(*,project_id:str,filters:list[dict],refresh:bool=False,organization_id:str|None=None,workspace_id:str|None=None,observe_type:str='trace',analytics:Any=None,timeout_ms:int=GRAPH_QUERY_TIMEOUT_MS)->dict[str,Any]:
    """The nodes and edges over the listed traces, or the traces of the listed spans."""
    del refresh,organization_id,workspace_id; filters=list(filters or []); deadline=ReadDeadline.start(timeout_ms)
    traces=_charts(analytics,project_id,filters,'day',timeout_ms,grain=observe_type).chosen_traces()
    builder=AgentGraphQueryBuilder(project_id,filters=[item for item in filters if BaseQueryBuilder.is_datetime_filter(item)],observe_type=observe_type,traces=traces); rows=_run(builder,analytics,deadline)
    return {**builder.format_result(rows,list(rows[0]) if rows else []),**_COMPLETE,'query_count':1,'query_rows_returned':len(rows)}
def normalize_eval_graph_output_type(req_data_config:dict[str,Any])->dict[str,Any]: return {**req_data_config,'output_type':normalize_eval_output_type(req_data_config.get('output_type'))}
def eval_config_of_project(project_id:str,config_id:Any)->Any:
    """The project's live eval config with this id; the results name no project."""
    from tracer.models.custom_eval_config import CustomEvalConfig
    return CustomEvalConfig.objects.select_related('eval_template').get(id=config_id,project_id=project_id,deleted=False)
def _eval_series(analytics,project_id,filters,interval,req_data_config,observe_type,timeout_ms,aggregation_context,organization_id,*,every:bool)->tuple[str,list[dict[str,Any]]]:
    config=eval_config_of_project(project_id,req_data_config.get('id')); template=config.eval_template
    kind=normalize_eval_output_type(req_data_config.get('eval_output_type') or req_data_config.get('output_type') or (template.config or {}).get('output','SCORE'))
    choices=[str(choice) for choice in req_data_config.get('choices') or template.choices or []]; chosen=req_data_config.get('value')
    if not every and kind=='CHOICES': choices=choices[:1] if chosen in (None,'') else [str(chosen)]
    reader=_charts(analytics,project_id,filters,interval,timeout_ms,grain=observe_type,context=aggregation_context,organization_id=organization_id)
    return kind,reader.eval_series(str(config.id),config.name or 'Unknown',kind,choices)
def fetch_eval_chart_series_ch(*,analytics:Any,project_id:str,filters:list[dict],interval:str,req_data_config:dict[str,Any],observe_type:str='trace',timeout_ms:int=GRAPH_QUERY_TIMEOUT_MS,refresh:bool=False,aggregation_context:str='trace',organization_id:str|None=None,workspace_id:str|None=None)->list[dict[str,Any]]:
    """Every series of an eval: one, or one for each of its choices."""
    del refresh,workspace_id
    return _eval_series(analytics,project_id,filters,interval,req_data_config,observe_type,timeout_ms,aggregation_context,organization_id,every=True)[1]
def fetch_eval_graph_ch(*,analytics:Any,project_id:str,filters:list[dict],interval:str,req_data_config:dict[str,Any],observe_type:str='trace',timeout_ms:int=GRAPH_QUERY_TIMEOUT_MS,refresh:bool=False,aggregation_context:str='trace',organization_id:str|None=None,workspace_id:str|None=None)->dict[str,Any]:
    """One series of an eval. ``value`` picks the choice, or the side of a pass
    or fail eval, whose share is drawn."""
    del refresh,workspace_id
    kind,series=_eval_series(analytics,project_id,filters,interval,req_data_config,observe_type,timeout_ms,aggregation_context,organization_id,every=False)
    if not series: return {'metric_name':str(req_data_config.get('id') or ''),'data':[],**_COMPLETE}
    graph=series[0]
    if kind=='PASS_FAIL' and not selected_pass_fail_value(req_data_config.get('value')):
        graph={**graph,'data':[{**point,'value':None if point['value'] is None else round(100-point['value'],9)} for point in graph['data']]}
    return graph
def fetch_annotation_graph_ch(*,analytics:Any,project_id:str,filters:list[dict],interval:str,req_data_config:dict[str,Any],observe_type:str,timeout_ms:int=GRAPH_QUERY_TIMEOUT_MS,refresh:bool=False,aggregation_context:str='trace',organization_id:str|None=None,workspace_id:str|None=None)->dict[str,Any]:
    del refresh,workspace_id
    label=annotation_label_of_project(project_id,req_data_config.get('id')); value=req_data_config.get('value'); output=_LABEL_OUTPUT.get(str(label.type),'float')
    # Without a chosen option there is nothing to take a share of: count.
    if output=='str_list' and value in (None,''): output='text'
    filters=list(filters or []); deadline=ReadDeadline.start(timeout_ms); targets=None
    if any(not BaseQueryBuilder.is_datetime_filter(item) for item in filters):
        reader=_charts(analytics,project_id,filters,interval,timeout_ms,grain=observe_type,context=aggregation_context,organization_id=organization_id)
        targets=reader.chosen_spans() if observe_type=='span' else reader.chosen_traces()
    builder=AnnotationGraphQueryBuilder(project_id,annotation_id=str(label.id),filters=filters,interval=interval,output_type=output,value=value,observe_type=observe_type,targets=targets); rows=_run(builder,analytics,deadline)
    points=builder.format_time_series([{'time_bucket':row['time_bucket'],'value':row['value'],'primary_traffic':row['count']} for row in rows],['time_bucket','value','primary_traffic'],interval,builder.start_date,builder.end_date)
    return {'metric_name':str(label.id),'name':label.name,'data':points,**_COMPLETE,'query_provenance':'exact_snapshot','query_count':1,'query_rows_returned':len(rows)}
__all__=['AnnotationLabelNotAvailableError','annotation_label_of_project']+[name for name in globals() if name.startswith(('fetch_','format_','degraded_','enforce_','graph_payload_','normalize_','stamp_'))]
