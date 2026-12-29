"""Voice simulation duration normalization and native component-cost billing.

Under Pricing V2, separate per-minute voice simulation pricing is retired and
voice simulation follows uniform simulation pricing (sandbox compute + model
credits). Native (non-harness) voice simulation calls emit their simulator
component provider cost (STT + LLM + TTS) as model credits while preserving
``voice_sim_minutes`` duration telemetry for backward compatibility and legacy
V1 ledgers.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import NAMESPACE_URL, uuid5

logger = logging.getLogger(__name__)

# Server-owned CallExecution.call_metadata flag written ONLY when the platform/
# system voice engine extracts verified simulator-leg costs in step 4. Never set
# on SIP outbound customer-account fetches or ALK/SDK result ingests.
SYSTEM_ENGINE_COSTS_METADATA_KEY = "system_engine_costs_verified"
# Server-owned too, written and cleared together with that flag: the simulator
# leg's cost in millionths of a dollar. The cent columns are each rounded to a
# whole cent, so their sum can be more than a cent off for a short call.
SYSTEM_ENGINE_COST_MICROS_METADATA_KEY = "system_engine_cost_micros"

VOICE_SIM_MIN_BILLABLE_SECONDS = Decimal(10)
_SECONDS_PER_MINUTE = Decimal(60)
# Matches the DecimalField precision used for voice_sim_minutes usage sums.
_MINUTES_QUANTUM = Decimal("0.000001")
_USD_QUANTUM = Decimal("0.000001")
_MICROS_PER_USD = Decimal(1_000_000)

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


def native_voice_fallback_provider_cost_usd(duration_seconds: Any) -> Decimal:
    """Estimated STT + LLM + TTS provider cost (USD) for a connected native voice call."""
    billable_secs = billable_voice_sim_seconds(duration_seconds)
    if billable_secs <= 0:
        return Decimal(0)
    return (billable_secs * NATIVE_VOICE_FALLBACK_COMPONENT_USD_PER_SECOND).quantize(
        _USD_QUANTUM, rounding=ROUND_HALF_UP
    )


def has_verified_system_engine_costs(call_metadata: Any) -> bool:
    """Return True only when the platform/system engine explicitly marked step-4 costs."""
    return (
        isinstance(call_metadata, dict)
        and call_metadata.get(SYSTEM_ENGINE_COSTS_METADATA_KEY) is True
    )


def mark_system_engine_costs(
    call_metadata: dict[str, Any],
    *,
    stt: Any = None,
    llm: Any = None,
    tts: Any = None,
    total: Any = None,
) -> None:
    """Mark the call's costs as the platform engine's own and keep their exact
    sum (dollars in): STT + LLM + TTS, or ``total`` when none is reported."""
    call_metadata[SYSTEM_ENGINE_COSTS_METADATA_KEY] = True
    usd = _positive_decimal(stt) + _positive_decimal(llm) + _positive_decimal(tts)
    micros = int(
        ((usd or _positive_decimal(total)) * _MICROS_PER_USD).quantize(
            Decimal(1), rounding=ROUND_HALF_UP
        )
    )
    if micros > 0:
        call_metadata[SYSTEM_ENGINE_COST_MICROS_METADATA_KEY] = micros
    else:
        call_metadata.pop(SYSTEM_ENGINE_COST_MICROS_METADATA_KEY, None)


def clear_system_engine_costs(call_metadata: dict[str, Any]) -> bool:
    """Drop both cost marks; True when there was one."""
    found = [
        key
        for key in (
            SYSTEM_ENGINE_COSTS_METADATA_KEY,
            SYSTEM_ENGINE_COST_MICROS_METADATA_KEY,
        )
        if key in call_metadata
    ]
    for key in found:
        del call_metadata[key]
    return bool(found)


def verified_system_engine_cost_micros(call_metadata: Any) -> int | None:
    """The exact cost kept with verified engine costs; None for a call that
    finished before it was kept."""
    if not has_verified_system_engine_costs(call_metadata):
        return None
    micros = call_metadata.get(SYSTEM_ENGINE_COST_MICROS_METADATA_KEY)
    if isinstance(micros, bool) or not isinstance(micros, int) or micros <= 0:
        return None
    return int(micros)


def native_voice_provider_cost_from_fields(
    *,
    duration_seconds: Any = None,
    stt_cost_cents: Any = None,
    llm_cost_cents: Any = None,
    tts_cost_cents: Any = None,
    cost_cents: Any = None,
    trust_cost_columns: bool = False,
    exact_cost_micros: int | None = None,
) -> Decimal:
    """Derive raw simulator component provider cost (USD) for one native voice call.

    Prices ONLY the platform simulator leg and never reads
    ``customer_cost_breakdown`` or ``provider_call_data`` (which concurrent
    client-artifact fetches can overwrite with the customer's own voice-agent
    costs). Cent columns (``stt_cost_cents``/``llm_cost_cents``/``tts_cost_cents``
    or total ``cost_cents``) are trusted ONLY when ``trust_cost_columns=True``
    (written by the platform/system engine in step 4 — never for SIP outbound
    customer-account fetches or ALK-ingested caller payloads):

    1. When ``trust_cost_columns`` is True: ``exact_cost_micros`` (see
       ``verified_system_engine_cost_micros``), or for a call without it the
       stored simulator-leg component cent columns (``stt_cost_cents +
       llm_cost_cents + tts_cost_cents``), or total ``cost_cents`` when
       per-stage cents are absent, floored by the per-second (10s-floor)
       duration estimate.
    2. Otherwise: strictly the per-second (10s-floor) duration-based STT + LLM +
       TTS component estimate (``$0`` when ``duration_seconds <= 0``).
    """
    floor_usd = native_voice_fallback_provider_cost_usd(duration_seconds)
    if duration_seconds is not None and floor_usd <= 0:
        return Decimal(0)

    if not trust_cost_columns:
        return floor_usd

    if exact_cost_micros:
        return max(Decimal(exact_cost_micros) / _MICROS_PER_USD, floor_usd)

    component_cents = (
        _positive_decimal(stt_cost_cents)
        + _positive_decimal(llm_cost_cents)
        + _positive_decimal(tts_cost_cents)
    )
    if component_cents > 0:
        measured_usd = (component_cents / Decimal("100")).quantize(
            _USD_QUANTUM, rounding=ROUND_HALF_UP
        )
        return max(measured_usd, floor_usd)

    total_cents = _positive_decimal(cost_cents)
    if total_cents > 0:
        measured_usd = (total_cents / Decimal("100")).quantize(
            _USD_QUANTUM, rounding=ROUND_HALF_UP
        )
        return max(measured_usd, floor_usd)

    return floor_usd


def native_voice_call_provider_cost_usd(call_execution: Any) -> Decimal:
    """Derive raw simulator component provider cost (USD) for a ``CallExecution``."""
    return native_voice_provider_cost_from_fields(
        duration_seconds=getattr(call_execution, "duration_seconds", None),
        stt_cost_cents=getattr(call_execution, "stt_cost_cents", None),
        llm_cost_cents=getattr(call_execution, "llm_cost_cents", None),
        tts_cost_cents=getattr(call_execution, "tts_cost_cents", None),
        cost_cents=getattr(call_execution, "cost_cents", None),
        trust_cost_columns=has_verified_system_engine_costs(
            getattr(call_execution, "call_metadata", None)
        ),
        exact_cost_micros=verified_system_engine_cost_micros(
            getattr(call_execution, "call_metadata", None)
        ),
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
    call_id = str(getattr(call_execution, "id", ""))
    if not org_id or not is_voice_per_minute_retired(str(org_id)):
        logger.warning(
            "native_voice_model_usage_not_emitted",
            extra={
                "call_execution_id": call_id,
                "org_id": str(org_id or ""),
                "reason": "v2_per_minute_not_retired",
            },
        )
        return False

    provider_cost_usd = native_voice_call_provider_cost_usd(call_execution)
    if provider_cost_usd <= 0:
        logger.warning(
            "native_voice_model_usage_not_emitted",
            extra={
                "call_execution_id": call_id,
                "org_id": str(org_id),
                "reason": "non_positive_provider_cost",
            },
        )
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
    emitted = emit_rl_environment_model_usage(
        org_id=str(org_id),
        provider_cost_usd=provider_cost_usd,
        event_id=resolved_event_id,
        workspace_id=workspace_id,
        properties={
            "source": source,
            "source_id": call_id,
            "call_type": "native_voice",
            "duration_seconds": getattr(call_execution, "duration_seconds", None),
            "billable_seconds": float(billable_secs),
            "provider_cost_usd": str(provider_cost_usd),
        },
    )
    if not emitted:
        logger.warning(
            "native_voice_model_usage_not_emitted",
            extra={
                "call_execution_id": call_id,
                "org_id": str(org_id),
                "event_id": resolved_event_id,
                "reason": "emitter_returned_false",
            },
        )
    return emitted
