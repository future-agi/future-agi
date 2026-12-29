"""
FI Native adapter — normalizes spans using fi.* convention to gen_ai.*.

Registered at lowest priority so foreign-format adapters get checked first.
"""

import json
from typing import Any

from tracer.utils.adapters.base import (
    BaseTraceAdapter,
    parse_json_attr,
    register_adapter,
    set_io_value,
)
from tracer.utils.otel import SpanAttributes


class FiNativeAdapter(BaseTraceAdapter):
    @property
    def source_name(self) -> str:
        return "traceai"

    def detect(self, attributes: dict[str, Any]) -> bool:
        return "fi.span.kind" in attributes

    def normalize(self, attributes: dict[str, Any]) -> dict[str, Any]:
        # Normalize fi.span.kind -> gen_ai.span.kind for downstream consistency
        fi_kind = attributes.get("fi.span.kind")
        if fi_kind and SpanAttributes.SPAN_KIND not in attributes:
            attributes[SpanAttributes.SPAN_KIND] = fi_kind

        # Normalize legacy fi.llm.input / fi.llm.output -> input.value / output.value
        for fi_key, std_key in (
            ("fi.llm.input", "input"),
            ("fi.llm.output", "output"),
        ):
            fi_val = attributes.get(fi_key)
            if fi_val is not None and attributes.get(f"{std_key}.value") is None:
                try:
                    set_io_value(attributes, std_key, parse_json_attr(fi_val))
                except (ValueError, TypeError, RecursionError):
                    attributes.pop(f"{std_key}.value", None)
                    attributes.pop(f"{std_key}.mime_type", None)

        # Ensure mime_type is populated when value exists without mime_type
        for prefix in ("input", "output"):
            val = attributes.get(f"{prefix}.value")
            if val is not None and attributes.get(f"{prefix}.mime_type") is None:
                if isinstance(val, str):
                    try:
                        json.loads(val)
                        attributes[f"{prefix}.mime_type"] = "application/json"
                    except (
                        ValueError,
                        TypeError,
                        RecursionError,
                    ):  # JSONDecodeError is a ValueError
                        attributes[f"{prefix}.mime_type"] = "text/plain"
                else:
                    attributes[f"{prefix}.mime_type"] = "text/plain"

        attributes["gen_ai.trace.source"] = self.source_name
        return attributes


register_adapter("fi_native", FiNativeAdapter(), priority=100)
