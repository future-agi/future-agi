"""TTFT filter expressions for native span columns."""

from __future__ import annotations

TTFT_ATTRIBUTE = "gen_ai.server.time_to_first_token"
TTFT_UNIT_ATTRIBUTE = "traceai.timing.server_ttft.unit"
TTFT_VALUE = "ifNull(s.ttft_ms, ifNull(JSONExtractFloat(s.attributes_extra, 'gen_ai.server.time_to_first_token'), 0))"
TTFT_FILTER_EXPRESSION = TTFT_VALUE

__all__ = ["TTFT_ATTRIBUTE", "TTFT_FILTER_EXPRESSION", "TTFT_UNIT_ATTRIBUTE", "TTFT_VALUE"]
