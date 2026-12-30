"""Voice call list as a constrained trace-root list."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .filters import TrajectDbFilterCompiler
from .trace_list import TraceListQueryBuilder

VOICE_CALL_ROOT_FILTER = {"column_id": "observation_type", "filter_config": {"filter_type": "text", "filter_op": "equals", "filter_value": "conversation"}, "_eval_task_trace_root": True}
VOICE_CALL_SIMULATOR_EXCLUSION_FILTER = {"column_id": "voice_call_id", "filter_config": {"filter_op": "not_equals", "filter_value": ""}}
VOICE_CALL_SIMULATOR_ONLY_FILTER = {"column_id": "voice_call_id", "filter_config": {"filter_op": "equals", "filter_value": ""}}
VAPI_PHONE_NUMBERS: tuple[str, ...] = ()


class VoiceCallFilterBuilder(TrajectDbFilterCompiler):
    pass


class VoiceCallListQueryBuilder(TraceListQueryBuilder):
    def __init__(self, *args: Any, simulation_filter: str = "include", **kwargs: Any) -> None:
        filters = list(kwargs.pop("filters", None) or [])
        super().__init__(*args, filters=[*filters, VOICE_CALL_ROOT_FILTER], simulation_filter=simulation_filter, **kwargs)
        self.simulation_filter = simulation_filter

    def build(self, **kwargs: Any) -> tuple[str, dict[str, Any]]:
        sql, params = super().build(**kwargs)
        return sql.replace("AND (s.observation_type = {observation_type_", "AND (s.observation_type = {observation_type_"), params

    @staticmethod
    def is_simulator_call(raw_log: Mapping[str, Any], provider: str, **_: Any) -> bool:
        return str(raw_log.get("provider") or provider).lower() in {"simulator", "vapi-simulator"}


VoiceCallListQueryBuilderV2 = VoiceCallListQueryBuilder

__all__ = ["VAPI_PHONE_NUMBERS", "VOICE_CALL_ROOT_FILTER", "VOICE_CALL_SIMULATOR_EXCLUSION_FILTER", "VOICE_CALL_SIMULATOR_ONLY_FILTER", "VoiceCallFilterBuilder", "VoiceCallListQueryBuilder", "VoiceCallListQueryBuilderV2"]
