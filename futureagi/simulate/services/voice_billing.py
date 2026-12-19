"""Voice simulation duration normalization and native component-cost billing.

Under Pricing V2, separate per-minute voice simulation pricing is retired and
voice simulation follows uniform simulation pricing (sandbox compute + model
credits). Native (non-harness) voice simulation calls emit their simulator
component provider cost (STT + LLM + TTS) as model credits while preserving
``voice_sim_minutes`` duration telemetry for backward compatibility and legacy
V1 ledgers.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import NAMESPACE_URL, uuid5

VOICE_SIM_MIN_BILLABLE_SECONDS = Decimal(10)
_SECONDS_PER_MINUTE = Decimal(60)
# Matches the DecimalField precision used for voice_sim_minutes usage sums.
_MINUTES_QUANTUM = Decimal("0.000001")
_USD_QUANTUM = Decimal("0.000001")

# Minimum per-call provider USD estimate used to gate V2 Developer admission on
# the funded model-credit dimension so zero-wallet accounts are hard-stopped.
NATIVE_VOICE_ADMISSION_ESTIMATE_USD_PER_CALL = Decimal("0.01")

# Conservative per-second component provider cost fallback (STT + LLM + TTS)
# used only when a connected native voice call has no measured provider cost
# breakdown (or sub-cent integer truncation). STT rate matches the Deepgram
# default in ``ee.voice.services.livekit.pricing``.
_FALLBACK_STT_USD_PER_SECOND = Decimal("0.000128")
_FALLBACK_LLM_USD_PER_SECOND = Decimal("0.000200")
_FALLBACK_TTS_USD_PER_SECOND = Decimal("0.000172")
NATIVE_VOICE_FALLBACK_COMPONENT_USD_PER_SECOND = (
    _FALLBACK_STT_USD_PER_SECOND
    + _FALLBACK_LLM_USD_PER_SECOND
    + _FALLBACK_TTS_USD_PER_SECOND
)

_VOICE_MODEL_EVENT_NO_START_MARKER = "nostart"


def billable_voice_sim_seconds(duration_seconds: Any) -> Decimal:
    """Seconds to bill for one call: 0 if it never connected, else at least 10."""
    if duration_seconds is None or isinstance(duration_seconds, bool):
        return Decimal(0)
    try:
        seconds = Decimal(str(duration_seconds))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)
    if not seconds.is_finite() or seconds <= 0:
        return Decimal(0)
    return max(VOICE_SIM_MIN_BILLABLE_SECONDS, seconds)


def voice_sim_seconds_to_minutes(billable_seconds: Decimal) -> Decimal:
    """Convert already-floored billable seconds to fractional minutes once."""
    return (Decimal(billable_seconds) / _SECONDS_PER_MINUTE).quantize(
        _MINUTES_QUANTUM, rounding=ROUND_HALF_UP
    )


def billable_voice_sim_minutes(duration_seconds: Any) -> Decimal:
    """Fractional billable minutes for one call (per second, 10s minimum)."""
    return voice_sim_seconds_to_minutes(billable_voice_sim_seconds(duration_seconds))


def _positive_decimal(value: Any) -> Decimal:
    if value is None or isinstance(value, bool):
        return Decimal(0)
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)
    if not dec.is_finite() or dec <= 0:
        return Decimal(0)
    return dec


def _component_cost_from_mapping(breakdown: Any) -> Decimal:
    """Sum measured STT + LLM + TTS USD costs from a provider cost breakdown."""
    if not isinstance(breakdown, Mapping):
        return Decimal(0)
    total = Decimal(0)
    for stage in ("stt", "llm", "tts"):
        raw = breakdown.get(stage)
        if isinstance(raw, Mapping):
            total += _positive_decimal(raw.get("cost"))
        else:
            total += _positive_decimal(raw)
    return total


def _provider_data_component_cost_usd(provider_call_data: Any) -> Decimal:
    """Extract measured STT + LLM + TTS USD cost from ``provider_call_data``."""
    if not isinstance(provider_call_data, Mapping):
        return Decimal(0)

    for key in ("costBreakdown", "cost_breakdown"):
        found = _component_cost_from_mapping(provider_call_data.get(key))
        if found > 0:
            return found

    for value in provider_call_data.values():
        if not isinstance(value, Mapping):
            continue
        for key in ("costBreakdown", "cost_breakdown"):
            found = _component_cost_from_mapping(value.get(key))
            if found > 0:
                return found
    return Decimal(0)


def native_voice_fallback_provider_cost_usd(duration_seconds: Any) -> Decimal:
    """Estimated STT + LLM + TTS provider cost (USD) for a connected native voice call."""
    billable_secs = billable_voice_sim_seconds(duration_seconds)
    if billable_secs <= 0:
        return Decimal(0)
    return (billable_secs * NATIVE_VOICE_FALLBACK_COMPONENT_USD_PER_SECOND).quantize(
        _USD_QUANTUM, rounding=ROUND_HALF_UP
    )


def native_voice_provider_cost_from_fields(
    *,
    duration_seconds: Any = None,
    stt_cost_cents: Any = None,
    llm_cost_cents: Any = None,
    tts_cost_cents: Any = None,
    cost_cents: Any = None,
    customer_cost_breakdown: Any = None,
    provider_call_data: Any = None,
) -> Decimal:
    """Derive raw simulator component provider cost (USD) for one native voice call.

    Priority:
    1. Sub-cent measured STT + LLM + TTS costs in ``customer_cost_breakdown``.
    2. Sub-cent measured STT + LLM + TTS costs in ``provider_call_data``.
    3. Stored integer cent columns (``stt_cost_cents + llm_cost_cents + tts_cost_cents``).
    4. Provider total ``cost_cents`` (when a provider reports total-only cost).
    5. Duration-based STT + LLM + TTS component estimate when the call connected
       (``duration_seconds > 0``) so a completed platform voice call is never $0.
    """
    breakdown_usd = _component_cost_from_mapping(customer_cost_breakdown)
    if breakdown_usd > 0:
        return breakdown_usd.quantize(_USD_QUANTUM, rounding=ROUND_HALF_UP)

    provider_usd = _provider_data_component_cost_usd(provider_call_data)
    if provider_usd > 0:
        return provider_usd.quantize(_USD_QUANTUM, rounding=ROUND_HALF_UP)

    component_cents = (
        _positive_decimal(stt_cost_cents)
        + _positive_decimal(llm_cost_cents)
        + _positive_decimal(tts_cost_cents)
    )
    if component_cents > 0:
        return (component_cents / Decimal("100")).quantize(
            _USD_QUANTUM, rounding=ROUND_HALF_UP
        )

    total_cents = _positive_decimal(cost_cents)
    if total_cents > 0:
        return (total_cents / Decimal("100")).quantize(
            _USD_QUANTUM, rounding=ROUND_HALF_UP
        )

    return native_voice_fallback_provider_cost_usd(duration_seconds)


def native_voice_call_provider_cost_usd(call_execution: Any) -> Decimal:
    """Derive raw simulator component provider cost (USD) for a ``CallExecution``."""
    return native_voice_provider_cost_from_fields(
        duration_seconds=getattr(call_execution, "duration_seconds", None),
        stt_cost_cents=getattr(call_execution, "stt_cost_cents", None),
        llm_cost_cents=getattr(call_execution, "llm_cost_cents", None),
        tts_cost_cents=getattr(call_execution, "tts_cost_cents", None),
        cost_cents=getattr(call_execution, "cost_cents", None),
        customer_cost_breakdown=getattr(
            call_execution, "customer_cost_breakdown", None
        ),
        provider_call_data=getattr(call_execution, "provider_call_data", None),
    )


def _voice_call_attempt_key(call_execution: Any) -> str:
    started_at = getattr(call_execution, "started_at", None)
    if not isinstance(started_at, datetime):
        return _VOICE_MODEL_EVENT_NO_START_MARKER
    if started_at.utcoffset() is None:
        started_at = started_at.replace(tzinfo=UTC)
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    return str((started_at - epoch) // timedelta(microseconds=1))


def native_voice_model_usage_event_id(call_execution: Any) -> str:
    """Deterministic model-credit usage event id for one attempt of a native voice call."""
    attempt_key = _voice_call_attempt_key(call_execution)
    return str(
        uuid5(
            NAMESPACE_URL,
            f"simulate:{call_execution.id}:voice_model_cost:{attempt_key}",
        )
    )


def is_voice_per_minute_retired(org_id: str | None = None) -> bool:
    """Return True when Pricing V2 has retired separate per-minute voice billing for ``org_id``.

    Returns False on OSS/self-hosted deployments, on legacy V1 paid orgs, and
    whenever the active V2 catalog still prices ``voice_sim_minutes`` > $0 so
    legacy V1 orgs and staged rollouts are never double-charged.
    """
    from simulate.services.harness_usage import _v2_dimension_unit_usd

    v2_voice_rate = _v2_dimension_unit_usd("voice_sim_minutes", org_id=org_id)
    return v2_voice_rate is not None and v2_voice_rate <= 0


def emit_native_voice_model_usage(
    call_execution: Any,
    *,
    org_id: str,
    event_id: str | None = None,
    source: str = "simulate",
) -> bool:
    """Emit a native voice call's component provider cost (STT + LLM + TTS) as model credits.

    Only emits when Pricing V2 has retired separate per-minute ``voice_sim_minutes``
    pricing for ``org_id``, preventing double-charging on legacy V1 ledgers or
    before the paired catalog retires per-minute voice billing.
    """
    if not org_id or not is_voice_per_minute_retired(str(org_id)):
        return False

    provider_cost_usd = native_voice_call_provider_cost_usd(call_execution)
    if provider_cost_usd <= 0:
        return False

    from simulate.services.harness_usage import emit_rl_environment_model_usage

    workspace_id = None
    test_exec = getattr(call_execution, "test_execution", None)
    run_test = getattr(test_exec, "run_test", None) if test_exec is not None else None
    if run_test is not None:
        workspace_id = getattr(run_test, "workspace_id", None)

    billable_secs = billable_voice_sim_seconds(
        getattr(call_execution, "duration_seconds", None)
    )
    resolved_event_id = event_id or native_voice_model_usage_event_id(call_execution)
    return emit_rl_environment_model_usage(
        org_id=str(org_id),
        provider_cost_usd=provider_cost_usd,
        event_id=resolved_event_id,
        workspace_id=workspace_id,
        properties={
            "source": source,
            "source_id": str(getattr(call_execution, "id", "")),
            "call_type": "native_voice",
            "duration_seconds": getattr(call_execution, "duration_seconds", None),
            "billable_seconds": float(billable_secs),
            "provider_cost_usd": str(provider_cost_usd),
        },
    )
