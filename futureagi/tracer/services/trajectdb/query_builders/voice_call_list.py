"""Voice call list as a constrained trace-root list."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .filters import TrajectDbFilterCompiler
from .trace_list import TraceListQueryBuilder


def _internal_flag(column: str, wanted: bool) -> dict[str, Any]:
    return {
        "column_id": column,
        "filter_config": {"col_type": "INTERNAL_ROOT_METRIC", "filter_type": "boolean", "filter_op": "equals", "filter_value": wanted},
        "_eval_task_trace_root": True,
    }


# The same as in ``trace_view_helpers``, which needs the app's models to import.
VOICE_CALL_ROOT_FILTER = {"column_id": "observation_type", "filter_config": {"col_type": "INTERNAL_ROOT_METRIC", "filter_type": "text", "filter_op": "equals", "filter_value": "conversation"}, "_eval_task_trace_root": True}
VOICE_CALL_SIMULATOR_EXCLUSION_FILTER = _internal_flag("simulator_call", False)
VOICE_CALL_SIMULATOR_ONLY_FILTER = _internal_flag("simulator_call", True)


def __getattr__(name: str) -> Any:
    if name == "VAPI_PHONE_NUMBERS":  # read from the settings, so not at import
        from tracer.services.simulator_phones import SIMULATOR_PHONE_NUMBERS

        return SIMULATOR_PHONE_NUMBERS
    raise AttributeError(name)


class VoiceCallFilterBuilder(TrajectDbFilterCompiler):
    pass


class VoiceCallListQueryBuilder(TraceListQueryBuilder):
    def __init__(self, *args: Any, simulation_filter: str = "include", **kwargs: Any) -> None:
        simulated = {"exclude": [VOICE_CALL_SIMULATOR_EXCLUSION_FILTER], "only": [VOICE_CALL_SIMULATOR_ONLY_FILTER]}.get(simulation_filter, [])
        filters = [*(kwargs.pop("filters", None) or []), VOICE_CALL_ROOT_FILTER, *simulated]
        super().__init__(*args, filters=filters, **kwargs)
        # The base would look for the mark alone, and a simulator's number says it too.
        self.voice_simulation_filter = simulation_filter

    @staticmethod
    def is_simulator_call(raw_log: Mapping[str, Any], provider: str, *, span_attributes: Mapping[str, Any] | None = None, resource_attributes: Mapping[str, Any] | None = None) -> bool:
        from .trace_view_helpers import VoiceViewListBuilder

        return VoiceViewListBuilder.is_simulator_call(raw_log, provider, span_attributes=span_attributes, resource_attributes=resource_attributes)


VoiceCallListQueryBuilderV2 = VoiceCallListQueryBuilder

__all__ = ["VAPI_PHONE_NUMBERS", "VOICE_CALL_ROOT_FILTER", "VOICE_CALL_SIMULATOR_EXCLUSION_FILTER", "VOICE_CALL_SIMULATOR_ONLY_FILTER", "VoiceCallFilterBuilder", "VoiceCallListQueryBuilder", "VoiceCallListQueryBuilderV2"]  # noqa: F822 - __getattr__ reads VAPI_PHONE_NUMBERS
