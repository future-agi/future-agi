"""Runtime latency reads over native spans."""
from __future__ import annotations
from typing import Any
from .trace_list import TraceListQueryBuilder

class RuntimeLatencyQueryBuilderV2(TraceListQueryBuilder):
    def build_runtime_latency_page(self, sort_params: list[dict[str,Any]]|None=None):
        if sort_params is not None: self.sort_params=list(sort_params)
        return self.build()
    def runtime_latency_page_rows(self, page: Any) -> list[dict[str,Any]]:
        if hasattr(page,'as_dicts'): return page.as_dicts()
        return list(page or [])
__all__=['RuntimeLatencyQueryBuilderV2']
