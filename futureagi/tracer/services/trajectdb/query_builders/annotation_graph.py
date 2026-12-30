"""Annotation/evaluation score graph queries against native ``scores``."""
from __future__ import annotations
from typing import Any
from .base import BaseQueryBuilder
from .dashboard_base import bucket_sql

class AnnotationGraphQueryBuilder(BaseQueryBuilder):
    def __init__(self, project_id: str, annotation_id: str | None = None, annotation_name: str = '', start_date: Any = None, end_date: Any = None, interval: str = 'hour', output_type: str = 'float', value: Any = None, filters: list[dict[str, Any]] | None = None, observe_type: str = 'trace', annotation_label_id: str | None = None, **kwargs: Any) -> None:
        if annotation_label_id is not None and annotation_id is None:
            annotation_id = annotation_label_id
        if isinstance(annotation_id, list) and filters is None:
            filters, annotation_id = annotation_id, None
        super().__init__(project_id, filters=filters, **kwargs)
        if start_date is not None:
            self.start_date = start_date
        if end_date is not None:
            self.end_date = end_date
        self.annotation_id = annotation_id or kwargs.get('score_name') or ''
        self.annotation_name, self.interval, self.output_type, self.value, self.observe_type = annotation_name or 'Unknown', interval, output_type, value, observe_type
    def build(self) -> tuple[str, dict[str, Any]]:
        params=dict(self.params); params.update(score_name=self.annotation_id, start_ns=int(self.start_date.timestamp()*1e9), end_ns=int(self.end_date.timestamp()*1e9))
        project='q.project_id = {project_id:String}' if not self.project_ids or len(self.project_ids)==1 else 'q.project_id IN {project_ids:Array(String)}'
        sql=f"SELECT {bucket_sql('day','q.created_ns')} AS time_bucket, q.name AS annotation, avg(ifNull(q.value_num,0)) AS value, count() AS count, countIf(q.pass) AS pass_count, countIf(NOT q.pass) AS fail_count FROM scores AS q WHERE {project} AND q.created_ns >= {{start_ns:Int64}} AND q.created_ns < {{end_ns:Int64}} AND ({{score_name:String}} = '' OR q.name = {{score_name:String}}) GROUP BY time_bucket, annotation ORDER BY time_bucket, annotation"
        return sql,params
    def format_result(self, rows:list[tuple], columns:list[str])->list[dict[str,Any]]: return [dict(zip(columns,r,strict=False)) for r in rows]

AnnotationGraphQueryBuilderV2=AnnotationGraphQueryBuilder
__all__=['AnnotationGraphQueryBuilder','AnnotationGraphQueryBuilderV2']
