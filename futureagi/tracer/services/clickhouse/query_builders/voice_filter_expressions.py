"""Canonical ClickHouse expressions for public voice-call system metrics.

These expressions match the normalized values returned by the voice-call list.
They deliberately use legacy span column tokens; the CH25 compiler rewrites
those tokens once at its schema boundary.
"""

from tracer.models.observability_provider import VOICE_CALL_PROVIDERS


def voice_conversation_root_expression(expression: str) -> str:
    """Restrict one public voice value to its rendered conversation root."""

    return (
        "if((parent_span_id IS NULL OR parent_span_id = '') "
        "AND observation_type = 'conversation', "
        f"({expression}), null)"
    )


def _raw_log_number(path: tuple[str, ...]) -> str:
    """Read one provider number from object, encoded-string, or Map raw_log."""

    quoted_path = ", ".join(f"'{part}'" for part in path)
    nested_path = f"'raw_log', {quoted_path}"
    encoded_raw_log = "JSONExtractString(span_attributes_raw, 'raw_log')"
    map_raw_log = "span_attr_str['raw_log']"
    return (
        "coalesce("
        f"if(JSONHas(span_attributes_raw, {nested_path}), "
        f"toFloat64OrNull(JSONExtractString(span_attributes_raw, {nested_path})), "
        "null), "
        f"if(JSONHas(span_attributes_raw, {nested_path}) AND "
        f"JSONType(span_attributes_raw, {nested_path}) IN "
        "('Int64', 'UInt64', 'Float64'), "
        f"JSONExtractFloat(span_attributes_raw, {nested_path}), null), "
        f"if(JSONHas({encoded_raw_log}, {quoted_path}), "
        f"toFloat64OrNull(JSONExtractString({encoded_raw_log}, {quoted_path})), "
        "null), "
        f"if(JSONHas({encoded_raw_log}, {quoted_path}) AND "
        f"JSONType({encoded_raw_log}, {quoted_path}) IN "
        "('Int64', 'UInt64', 'Float64'), "
        f"JSONExtractFloat({encoded_raw_log}, {quoted_path}), null), "
        f"if(JSONHas({map_raw_log}, {quoted_path}), "
        f"toFloat64OrNull(JSONExtractString({map_raw_log}, {quoted_path})), "
        "null), "
        f"if(JSONHas({map_raw_log}, {quoted_path}) AND "
        f"JSONType({map_raw_log}, {quoted_path}) IN "
        "('Int64', 'UInt64', 'Float64'), "
        f"JSONExtractFloat({map_raw_log}, {quoted_path}), null)"
        ")"
    )


def _raw_log_string(path: tuple[str, ...]) -> str:
    """Read one provider string from object or encoded-string raw_log."""

    quoted_path = ", ".join(f"'{part}'" for part in path)
    nested_path = f"'raw_log', {quoted_path}"
    encoded_raw_log = "JSONExtractString(span_attributes_raw, 'raw_log')"
    map_raw_log = "span_attr_str['raw_log']"
    return (
        "coalesce("
        f"nullIf(JSONExtractString(span_attributes_raw, {nested_path}), ''), "
        f"nullIf(JSONExtractString({encoded_raw_log}, {quoted_path}), ''), "
        f"nullIf(JSONExtractString({map_raw_log}, {quoted_path}), '')"
        ")"
    )


_RAW_RETELL_COST_CENTS = _raw_log_number(("call_cost", "combined_cost"))
_RAW_VAPI_COST_DOLLARS = _raw_log_number(("cost",))
_RAW_ELEVEN_LABS_COST_CENTS = _raw_log_number(("metadata", "cost"))
_RAW_PRICE_DOLLARS = _raw_log_number(("price",))
# ProviderChoices values are fixed identifiers, so plain quoting is safe.
_VOICE_CALL_PROVIDERS_SQL = ", ".join(
    f"'{provider.value}'" for provider in VOICE_CALL_PROVIDERS
)


def voice_provider_expression(provider: str, span_attr_str: str) -> str:
    """The voice provider of a call root, from its provider and string map.

    The ``provider`` column can hold the assistant's LLM provider (the
    collector ranks ``gen_ai.provider.name`` above ``gen_ai.system``), so a
    label that names no voice provider falls back to ``gen_ai.system``, then
    to Vapi. ``ObservabilityService.resolve_voice_provider`` is the Python
    side of this rule.
    """

    voice_provider = f"lowerUTF8(toString({provider}))"
    gen_ai_system = (
        f"lowerUTF8(toString(if(mapContains({span_attr_str}, 'gen_ai.system'), "
        f"{span_attr_str}['gen_ai.system'], '')))"
    )
    return (
        "multiIf("
        f"{voice_provider} IN ({_VOICE_CALL_PROVIDERS_SQL}), {voice_provider}, "
        f"{gen_ai_system} IN ({_VOICE_CALL_PROVIDERS_SQL}), {gen_ai_system}, "
        "'vapi')"
    )


_VOICE_RESOLVED_PROVIDER = voice_provider_expression("provider", "span_attr_str")

_VOICE_STORED_STATUS = (
    "if(mapContains(span_attr_str, 'call.status'), "
    "nullIf(span_attr_str['call.status'], ''), null)"
)
_VOICE_HAS_NONEMPTY_RAW_LOG = (
    "((JSONHas(span_attributes_raw, 'raw_log') AND "
    "JSONExtractRaw(span_attributes_raw, 'raw_log') NOT IN "
    "('', '{}', 'null', '\"\"', '\"{}\"', '\"null\"')) OR "
    "(mapContains(span_attr_str, 'raw_log') AND "
    "span_attr_str['raw_log'] NOT IN ('', '{}', 'null')))"
)


def _canonical_voice_status(expression: str) -> str:
    """Map one list-consumer status source to the public five-value vocabulary."""

    normalized = f"lowerUTF8(trimBoth(toString({expression})))"
    return (
        "multiIf("
        f"{normalized} IN "
        "('ended', 'done', 'complete', 'completed', 'success', 'succeeded', 'ok'), "
        "'completed', "
        f"{normalized} IN "
        "('in-progress', 'in_progress', 'ongoing', 'started', 'initiated', "
        "'processing', 'scheduled', 'created', 'dialing', 'connecting', "
        "'ringing', 'queued', 'pending'), 'in-progress', "
        f"{normalized} IN "
        "('failed', 'failure', 'error', 'errored'), 'failed', "
        f"{normalized} IN "
        "('dropped', 'cancelled', 'canceled', 'aborted', 'hung-up', 'hung_up'), "
        "'dropped', "
        f"{normalized} IN "
        "('not-connected', 'not_connected', 'no-answer', 'no_answer', "
        "'unanswered', 'busy'), 'not-connected', "
        f"if(isNull({expression}) OR {normalized} = '', "
        "CAST(NULL AS Nullable(String)), 'in-progress'))"
    )


_VOICE_CANONICAL_STORED_STATUS = _canonical_voice_status(_VOICE_STORED_STATUS)
_VOICE_VAPI_RAW_STATUS = _raw_log_string(("status",))
_VOICE_RETELL_RAW_STATUS = _raw_log_string(("call_status",))
_VOICE_OTHER_RAW_STATUS = _canonical_voice_status(_raw_log_string(("status",)))
_VOICE_STORED_COST_CENTS = (
    "coalesce("
    "if(mapContains(span_attr_num, 'combined_cost'), "
    "span_attr_num['combined_cost'], null), "
    "if(mapContains(span_attr_num, 'cost_breakdown.total'), "
    "span_attr_num['cost_breakdown.total'] * 100, null), "
    "CAST(NULL AS Nullable(Float64)))"
)
VOICE_COST_CENTS_FILTER_EXPRESSION = (
    "multiIf("
    f"NOT {_VOICE_HAS_NONEMPTY_RAW_LOG}, {_VOICE_STORED_COST_CENTS}, "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'retell', {_RAW_RETELL_COST_CENTS}, "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'eleven_labs', "
    f"{_RAW_ELEVEN_LABS_COST_CENTS}, "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'bland', {_RAW_PRICE_DOLLARS} * 100, "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'twilio', "
    f"abs({_RAW_PRICE_DOLLARS}) * 100, "
    f"{_RAW_VAPI_COST_DOLLARS} * 100)"
)
_VOICE_OTLP_CALL_ID = (
    "nullIf(JSONExtractString(span_attributes_raw, 'metadata', "
    "'call_execution_id'), '')"
)
VOICE_CALL_ID_FILTER_EXPRESSION = (
    "multiIf("
    f"NOT {_VOICE_HAS_NONEMPTY_RAW_LOG}, {_VOICE_OTLP_CALL_ID}, "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'retell', {_raw_log_string(('call_id',))}, "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'eleven_labs', "
    f"{_raw_log_string(('conversation_id',))}, "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'bland', {_raw_log_string(('call_id',))}, "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'twilio', {_raw_log_string(('sid',))}, "
    f"{_raw_log_string(('id',))})"
)
_VOICE_STORED_CALL_TYPE = (
    "if(mapContains(span_attr_str, 'call_type'), "
    "nullIf(span_attr_str['call_type'], ''), null)"
)
_VOICE_VAPI_RAW_CALL_TYPE = _raw_log_string(("type",))
VOICE_CALL_TYPE_FILTER_EXPRESSION = (
    "multiIf("
    f"NOT {_VOICE_HAS_NONEMPTY_RAW_LOG}, {_VOICE_STORED_CALL_TYPE}, "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'retell', "
    f"{_raw_log_string(('direction',))}, "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'vapi', "
    f"if({_VOICE_VAPI_RAW_CALL_TYPE} = 'inboundPhoneCall', "
    "'inbound', 'outbound'), "
    "CAST(NULL AS Nullable(String)))"
)
VOICE_CALL_STATUS_FILTER_EXPRESSION = (
    "multiIf("
    f"NOT {_VOICE_HAS_NONEMPTY_RAW_LOG}, "
    f"coalesce({_VOICE_CANONICAL_STORED_STATUS}, 'completed'), "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'retell', "
    f"coalesce({_canonical_voice_status(_VOICE_RETELL_RAW_STATUS)}, 'in-progress'), "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'vapi', "
    f"if({_VOICE_VAPI_RAW_STATUS} = 'ended', 'completed', 'in-progress'), "
    f"{_VOICE_OTHER_RAW_STATUS})"
)
_VOICE_STORED_ENDED_REASON = (
    "if(mapContains(span_attr_str, 'ended_reason'), "
    "nullIf(span_attr_str['ended_reason'], ''), null)"
)
_VOICE_VAPI_RAW_ENDED_REASON = _raw_log_string(("endedReason",))
_VOICE_RETELL_RAW_ENDED_REASON = _raw_log_string(("disconnection_reason",))
VOICE_ENDED_REASON_FILTER_EXPRESSION = (
    "multiIf("
    f"NOT {_VOICE_HAS_NONEMPTY_RAW_LOG}, {_VOICE_STORED_ENDED_REASON}, "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'retell', "
    f"coalesce({_VOICE_RETELL_RAW_ENDED_REASON}, {_VOICE_STORED_ENDED_REASON}), "
    f"({_VOICE_RESOLVED_PROVIDER}) = 'vapi', "
    f"coalesce({_VOICE_VAPI_RAW_ENDED_REASON}, {_VOICE_STORED_ENDED_REASON}), "
    f"{_VOICE_STORED_ENDED_REASON})"
)


VOICE_DURATION_FILTER_EXPRESSION = (
    "multiIf("
    "mapContains(span_attr_num, 'call.duration'), "
    "toInt64(span_attr_num['call.duration']), "
    f"NOT {_VOICE_HAS_NONEMPTY_RAW_LOG} AND end_time IS NOT NULL, "
    "greatest(toInt64(0), intDiv(toUnixTimestamp64Micro(end_time) "
    "- toUnixTimestamp64Micro(start_time), 1000000)), "
    "CAST(NULL AS Nullable(Int64)))"
)


VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS = {
    "call_status": VOICE_CALL_STATUS_FILTER_EXPRESSION,
    "cost_cents": VOICE_COST_CENTS_FILTER_EXPRESSION,
    "call_id": VOICE_CALL_ID_FILTER_EXPRESSION,
    "call_type": VOICE_CALL_TYPE_FILTER_EXPRESSION,
    "ended_reason": VOICE_ENDED_REASON_FILTER_EXPRESSION,
}

# The public expressions above intentionally describe only value normalization:
# the voice list and value picker already constrain their source rows. Generic
# trace/span/graph compilers must carry the same row-domain constraint so an
# ordinary root or child span cannot inherit voice defaults such as completed.
VOICE_NORMALIZED_ROOT_SYSTEM_METRIC_EXPRS = {
    key: voice_conversation_root_expression(expression)
    for key, expression in VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS.items()
}


__all__ = [
    "VOICE_CALL_ID_FILTER_EXPRESSION",
    "VOICE_CALL_STATUS_FILTER_EXPRESSION",
    "VOICE_CALL_TYPE_FILTER_EXPRESSION",
    "VOICE_COST_CENTS_FILTER_EXPRESSION",
    "VOICE_DURATION_FILTER_EXPRESSION",
    "VOICE_ENDED_REASON_FILTER_EXPRESSION",
    "VOICE_NORMALIZED_ROOT_SYSTEM_METRIC_EXPRS",
    "VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS",
    "voice_conversation_root_expression",
    "voice_provider_expression",
]
