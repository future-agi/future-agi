"""Voice-call predicates using TrajectDB's native Map and JSON functions."""

from __future__ import annotations

from tracer.services.trajectdb.params import text_literal


def voice_conversation_root_expression(expression: str) -> str:
    return f"({expression} = 'conversation' OR lower({expression}) = 'voice')"


def _raw_log_string(path: tuple[str, ...]) -> str:
    key = text_literal(".".join(path))
    return f"ifNull(JSONExtractString(s.attributes_extra, {key}), ifNull(s.attributes[{key}], ''))"


def _raw_log_number(path: tuple[str, ...]) -> str:
    key = text_literal(".".join(path))
    return f"ifNull(JSONExtractFloat(s.attributes_extra, {key}), toFloat64OrNull(toString(s.attributes[{key}])))"


def voice_provider_expression(provider: str, span_attr_str: str = "s.attributes") -> str:
    return f"ifNull({span_attr_str}['voice.provider'], ifNull({span_attr_str}['provider'], '')) = {text_literal(provider)}"


def _canonical_voice_status(expression: str) -> str:
    return f"lower(ifNull({expression}, ''))"


VOICE_COST_CENTS_FILTER_EXPRESSION = "ifNull(s.cost_usd, 0) * 100"
VOICE_CALL_ID_FILTER_EXPRESSION = _raw_log_string(("voice", "call_id"))
VOICE_CALL_TYPE_FILTER_EXPRESSION = _raw_log_string(("voice", "call_type"))
VOICE_CALL_STATUS_FILTER_EXPRESSION = _canonical_voice_status(_raw_log_string(("voice", "status")))
VOICE_ENDED_REASON_FILTER_EXPRESSION = _raw_log_string(("voice", "ended_reason"))
VOICE_DURATION_FILTER_EXPRESSION = "ifNull(s.duration_ms, 0)"
VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS = {"voice_cost_cents": VOICE_COST_CENTS_FILTER_EXPRESSION, "voice_call_id": VOICE_CALL_ID_FILTER_EXPRESSION, "voice_call_type": VOICE_CALL_TYPE_FILTER_EXPRESSION, "voice_call_status": VOICE_CALL_STATUS_FILTER_EXPRESSION, "voice_ended_reason": VOICE_ENDED_REASON_FILTER_EXPRESSION, "voice_duration_ms": VOICE_DURATION_FILTER_EXPRESSION}
VOICE_NORMALIZED_ROOT_SYSTEM_METRIC_EXPRS = VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS.copy()

__all__ = ["VOICE_CALL_ID_FILTER_EXPRESSION", "VOICE_CALL_STATUS_FILTER_EXPRESSION", "VOICE_CALL_TYPE_FILTER_EXPRESSION", "VOICE_COST_CENTS_FILTER_EXPRESSION", "VOICE_DURATION_FILTER_EXPRESSION", "VOICE_ENDED_REASON_FILTER_EXPRESSION", "VOICE_NORMALIZED_ROOT_SYSTEM_METRIC_EXPRS", "VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS", "voice_conversation_root_expression", "voice_provider_expression"]
