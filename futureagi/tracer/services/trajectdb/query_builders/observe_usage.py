"""Usage helpers for Observe trace lists."""
from __future__ import annotations
from typing import Any
from .trace_list import TraceListQueryBuilder
from .filters import TrajectDbFilterCompiler

def usage_column(item:dict[str,Any])->str|None:
    key=str(item.get('column_id') or item.get('columnId') or '')
    return {'cost':'cost_usd','total_cost':'cost_usd','tokens':'total_tokens','total_tokens':'total_tokens','input_tokens':'input_tokens','output_tokens':'output_tokens'}.get(key)
def content_filter(item:dict[str,Any])->bool: return str(item.get('column_id') or item.get('columnId') or '') in {'input','output'}
def trace_id_list_filter(item:dict[str,Any])->bool: return str(item.get('column_id') or item.get('columnId') or '') == 'trace_id'
class ObserveUsageFilterBuilderV2(TrajectDbFilterCompiler): pass
class ObserveTraceListQueryBuilderV2(TraceListQueryBuilder):
    def build_usage_sorted_query(self, sort_params, *, count_only=False, include_total=False):
        del count_only, include_total; self.sort_params=list(sort_params or []); return self.build()
__all__=['ObserveTraceListQueryBuilderV2','ObserveUsageFilterBuilderV2','content_filter','trace_id_list_filter','usage_column']
