"""User-level time series computed from native spans."""
from __future__ import annotations
from typing import Any
from .base import BaseQueryBuilder
from .dashboard_base import bucket_sql
from .filters import TrajectDbFilterCompiler

class UserTimeSeriesQueryBuilder(BaseQueryBuilder):
    def __init__(self, project_id: str, filters: list[dict[str, Any]] | None = None, interval: str = "day", **kwargs: Any) -> None:
        super().__init__(project_id, filters=filters, **kwargs); self.interval=interval
    def build(self) -> tuple[str, dict[str, Any]]:
        params=dict(self.params); params.update(start_ns=int(self.start_date.timestamp()*1e9), end_ns=int(self.end_date.timestamp()*1e9))
        compiler=TrajectDbFilterCompiler(alias="s"); extra,p=compiler.compile(self.filters); params.update(p)
        where=f"{self.project_where('s')} AND s.start_ns >= {{start_ns:Int64}} AND s.start_ns < {{end_ns:Int64}} AND ifNull(s.user_id, '') != ''"
        if extra != '1 = 1': where += f" AND ({extra})"
        bucket=bucket_sql(self.interval,'user_start')
        sql=f"""SELECT {bucket} AS time_bucket, uniqExact(user_id) AS active_users,
          avg(user_latency) AS avg_latency, sum(user_tokens) AS total_tokens,
          sumKahan(user_cost) AS total_cost, avg(user_cost) AS avg_cost_per_user,
          avg(user_traces) AS avg_traces_per_user, countIf(user_error = 1) * 100.0 / greatest(count(), 1) AS error_rate
        FROM (SELECT s.user_id, min(s.start_ns) AS user_start, avg(ifNull(s.duration_ms,0)) AS user_latency,
          sum(ifNull(s.total_tokens,0)) AS user_tokens, sumKahan(ifNull(s.cost_usd,0)) AS user_cost,
          uniqExact(s.trace_id) AS user_traces, max(if(s.status = 'ERROR' OR s.status = 'error',1,0)) AS user_error
          FROM spans AS s WHERE {where} GROUP BY s.user_id) AS users
        GROUP BY time_bucket ORDER BY time_bucket"""
        return sql,params
    def format_result(self, rows:list[tuple], columns:list[str])->dict[str,list[dict[str,Any]]]:
        data=[dict(zip(columns,r,strict=False)) for r in rows]; return {k:[{"timestamp":x.get('time_bucket'),"value":x.get(col,0)} for x in data] for k,col in {'active_users':'active_users','latency':'avg_latency','tokens':'total_tokens','cost':'total_cost','avg_cost_per_user':'avg_cost_per_user','avg_traces_per_user':'avg_traces_per_user','error_rate':'error_rate'}.items()}

UserTimeSeriesQueryBuilderV2=UserTimeSeriesQueryBuilder
UserDetailTimeSeriesQueryBuilderV2=UserTimeSeriesQueryBuilder
__all__=['UserTimeSeriesQueryBuilder','UserTimeSeriesQueryBuilderV2','UserDetailTimeSeriesQueryBuilderV2']
