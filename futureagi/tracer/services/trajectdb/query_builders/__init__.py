"""TrajectDB-native Observe query builders.

All builders produce parameterized TrajectDB SQL.  No ClickHouse FINAL,
argMax tuple collapse, estimate probes, shadow dispatch or fallback is used.
"""

from importlib import import_module
from typing import Any

from .base import BaseQueryBuilder, NIL_UUID
from .filters import ClickHouseFilterBuilderV2, FilterCompiler, FilterTranslationError, TrajectDbFilterBuilder, TrajectDbFilterCompiler, UnknownFilterColumnError, compile_filters
from .session_analytics import SessionAnalyticsQueryBuilder, SessionAnalyticsQueryBuilderV2
from .session_detail import SessionDetailQueryBuilder, SessionDetailQueryBuilderV2
from .session_list import SessionListQueryBuilder, SessionListQueryBuilderV2
from .span_list import SpanListQueryBuilder, SpanListQueryBuilderV2
from .trace_detail import TraceDetailHandler, TraceDetailHandlerV2, TraceDetailQueryBuilder
from .trace_list import TraceListQueryBuilder, TraceListQueryBuilderV2
from .user_list import UserListQueryBuilder, UserListQueryBuilderV2
from .voice_call_list import VoiceCallListQueryBuilder, VoiceCallListQueryBuilderV2

ObserveTraceListQueryBuilderV2 = TraceListQueryBuilder
ObserveSpanListQueryBuilderV2 = SpanListQueryBuilder
ObserveSessionListQueryBuilderV2 = SessionListQueryBuilder

__all__ = ["BaseQueryBuilder", "ClickHouseFilterBuilderV2", "FilterCompiler", "FilterTranslationError", "NIL_UUID", "ObserveSessionListQueryBuilderV2", "ObserveSpanListQueryBuilderV2", "ObserveTraceListQueryBuilderV2", "SessionAnalyticsQueryBuilder", "SessionAnalyticsQueryBuilderV2", "SessionDetailQueryBuilder", "SessionDetailQueryBuilderV2", "SessionListQueryBuilder", "SessionListQueryBuilderV2", "SpanListQueryBuilder", "SpanListQueryBuilderV2", "TraceDetailHandler", "TraceDetailHandlerV2", "TraceDetailQueryBuilder", "TraceListQueryBuilder", "TraceListQueryBuilderV2", "TrajectDbFilterBuilder", "TrajectDbFilterCompiler", "UnknownFilterColumnError", "UserListQueryBuilder", "UserListQueryBuilderV2", "VoiceCallListQueryBuilder", "VoiceCallListQueryBuilderV2", "compile_filters"]

# WS-CH-05 dashboard, graph, monitor and dataset builders
from .dashboard_base import DashboardQueryBuilderBase
from .dashboard import DashboardQueryBuilder, DashboardQueryBuilderV2, InvalidMetricCombinationError
from .expressions import *
from .graph_monetary_usage import graph_monetary_rows_sql
from .agent_graph import AgentGraphQueryBuilder, AgentGraphQueryBuilderV2
from .annotation_graph import AnnotationGraphQueryBuilder, AnnotationGraphQueryBuilderV2
from .error_analysis import ErrorAnalysisQueryBuilder
from .eval_metrics import EvalMetricsRawQueryBuilder, EvalMetricsQueryBuilder, EvalMetricsQueryBuilderV2
from .monitor_metrics import MonitorMetricsQueryBuilder, MonitorMetricsQueryBuilderV2
from .observe_runtime import RuntimeLatencyQueryBuilderV2
from .observe_usage import ObserveTraceListQueryBuilderV2, ObserveUsageFilterBuilderV2
from .time_series import TimeSeriesQueryBuilder, GraphCostCoverage, GraphCostCoverageBucket
from .session_time_series import SessionTimeSeriesQueryBuilder, SessionRollupTimeSeriesQueryBuilder
from .user_time_series import UserTimeSeriesQueryBuilder, UserTimeSeriesQueryBuilderV2, UserDetailTimeSeriesQueryBuilderV2
from .dataset_dashboard import DatasetQueryBuilder, DatasetDashboardQueryBuilder
from .simulation_dashboard import SimulationQueryBuilder, SimulationDashboardQueryBuilder

__all__ += [
    "AgentGraphQueryBuilder", "AgentGraphQueryBuilderV2", "AnnotationGraphQueryBuilder", "AnnotationGraphQueryBuilderV2",
    "DashboardQueryBuilder", "DashboardQueryBuilderBase", "DashboardQueryBuilderV2", "DatasetDashboardQueryBuilder", "DatasetQueryBuilder",
    "ErrorAnalysisQueryBuilder", "EvalMetricsRawQueryBuilder", "EvalMetricsQueryBuilder", "EvalMetricsQueryBuilderV2", "GraphCostCoverage", "GraphCostCoverageBucket",
    "InvalidMetricCombinationError", "MonitorMetricsQueryBuilder", "MonitorMetricsQueryBuilderV2", "ObserveTraceListQueryBuilderV2", "ObserveUsageFilterBuilderV2",
    "RuntimeLatencyQueryBuilderV2", "SessionRollupTimeSeriesQueryBuilder", "SessionTimeSeriesQueryBuilder", "SimulationDashboardQueryBuilder", "SimulationQueryBuilder",
    "TimeSeriesQueryBuilder", "UserDetailTimeSeriesQueryBuilderV2", "UserTimeSeriesQueryBuilder", "UserTimeSeriesQueryBuilderV2", "graph_monetary_rows_sql",
]

# WS-CH-06 modules. Their names repeat between them (KINDS, SCORE, bucket_sql),
# so each is exported as a module. They load on first use: session_trace_evidence
# and trace_skills reach into the application, which imports this package.
_MODULES = (
    "insights_split", "run_session_evals", "run_summary", "session_trace_evidence", "skill_runtime", "trace_skills",
    "why_behaviour", "why_compare", "why_decompose", "why_events", "why_series",
)
__all__ += _MODULES


def __getattr__(name: str) -> Any:
    if name in _MODULES:
        return import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*globals(), *_MODULES})
