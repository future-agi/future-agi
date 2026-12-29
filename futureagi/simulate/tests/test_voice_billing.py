"""Voice simulation call duration normalization helpers (per-second, 10s floor)."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.services.voice_billing import (
    billable_voice_sim_minutes,
    billable_voice_sim_seconds,
    voice_sim_seconds_to_minutes,
)

# Legacy/custom per-minute rate fixtures used solely to verify per-second duration math.
# Under Pricing V2, separate per-minute voice simulation pricing is retired in favor
# of uniform simulation pricing (sandbox compute + model credits).
SAMPLE_RATE_A = Decimal("0.08")
SAMPLE_RATE_B = Decimal("0.04")
BOUNDARIES = [1, 10, 11, 59, 60, 61]


@pytest.mark.parametrize(
    ("duration", "seconds"),
    [(1, 10), (10, 10), (11, 11), (59, 59), (60, 60), (61, 61), (89, 89)],
)
def test_billable_seconds_floor_is_10s(duration, seconds):
    assert billable_voice_sim_seconds(duration) == Decimal(seconds)


@pytest.mark.parametrize("duration", [None, 0, -5, "", "abc", True, float("nan")])
def test_calls_that_never_connected_bill_nothing(duration):
    assert billable_voice_sim_seconds(duration) == Decimal(0)
    assert billable_voice_sim_minutes(duration) == Decimal(0)


def test_61_seconds_is_not_two_minutes():
    assert billable_voice_sim_minutes(61) == Decimal("1.016667")
    assert billable_voice_sim_minutes(60) == Decimal("1.000000")
    # The old round()-based emit billed 89 s as 1 minute.
    assert billable_voice_sim_minutes(89) == Decimal("1.483333")


@pytest.mark.parametrize(
    "rate", [SAMPLE_RATE_A, SAMPLE_RATE_B], ids=["rate_a", "rate_b"]
)
@pytest.mark.parametrize("duration", BOUNDARIES)
def test_cost_is_per_second_at_the_published_rate(rate, duration):
    billed_seconds = max(10, duration)
    usd = (billable_voice_sim_minutes(duration) * rate).quantize(Decimal("0.0001"))
    expected = (Decimal(billed_seconds) * rate / 60).quantize(Decimal("0.0001"))
    assert usd == expected


def test_10s_call_scales_proportionally_not_whole_minute():
    usd = (billable_voice_sim_minutes(10) * SAMPLE_RATE_A).quantize(Decimal("0.0001"))
    assert usd == Decimal("0.0133")


def test_seconds_convert_to_minutes_once():
    total = sum((billable_voice_sim_seconds(d) for d in (10, 10, 10)), Decimal(0))
    assert voice_sim_seconds_to_minutes(total) == Decimal("0.500000")


def _call_model(*durations):
    """Stand-in for CallExecution whose query yields voice calls of `durations`."""
    from simulate.models import CallExecution

    voice = CallExecution.SimulationCallType.VOICE
    manager = MagicMock()
    manager.filter.return_value.values_list.return_value = [
        (voice, d) for d in durations
    ]
    return SimpleNamespace(
        no_workspace_objects=manager,
        SimulationCallType=CallExecution.SimulationCallType,
    )


@pytest.mark.parametrize(
    "rate", [SAMPLE_RATE_A, SAMPLE_RATE_B], ids=["rate_a", "rate_b"]
)
@pytest.mark.parametrize("duration", BOUNDARIES)
def test_native_run_usage_and_cost_bill_per_second(rate, duration):
    """Run cost, run caps and resume checks read native_sim_usd/native_sim_usage."""
    from simulate.services import harness_usage

    with (
        patch.object(harness_usage, "CallExecution", _call_model(duration)),
        patch.object(harness_usage, "is_oss", return_value=False),
        patch.object(harness_usage, "_paid_unit_usd", return_value=rate),
    ):
        usage = harness_usage.native_sim_usage("exec")
        usd, _ = harness_usage.native_sim_usd("exec", config=SimpleNamespace())

    assert usage["voice_sim_minutes"] == billable_voice_sim_minutes(duration)
    assert usd == (Decimal(max(10, duration)) * rate / 60).quantize(Decimal("0.0001"))


def test_native_run_usage_sums_seconds_before_dividing():
    from simulate.services import harness_usage

    with patch.object(harness_usage, "CallExecution", _call_model(10, 61, 5)):
        usage = harness_usage.native_sim_usage("exec")
    # 10 + 61 + 10 (floor) = 81 seconds, not 1 + 2 + 1 whole minutes.
    assert usage["voice_sim_minutes"] == Decimal("1.350000")


def test_native_voice_component_provider_cost_priority():
    """Simulator-leg cents take priority over total cost_cents, with duration floor."""
    from simulate.services.voice_billing import (
        SYSTEM_ENGINE_COSTS_METADATA_KEY,
        native_voice_call_provider_cost_usd,
        native_voice_fallback_provider_cost_usd,
    )

    verified_meta = {SYSTEM_ENGINE_COSTS_METADATA_KEY: True}

    # 1. Stored simulator-leg component cents (STT + LLM + TTS) above duration floor
    call_cents = SimpleNamespace(
        duration_seconds=60,
        customer_cost_breakdown=None,
        provider_call_data={},
        stt_cost_cents=2,
        llm_cost_cents=3,
        tts_cost_cents=1,
        cost_cents=9,
        call_metadata=verified_meta,
    )
    assert native_voice_call_provider_cost_usd(call_cents) == Decimal("0.060000")

    # 2. Integer-cent truncation below duration estimate uses duration estimate as floor
    call_truncated = SimpleNamespace(
        duration_seconds=60,
        customer_cost_breakdown=None,
        provider_call_data={},
        stt_cost_cents=0,
        llm_cost_cents=1,
        tts_cost_cents=0,
        cost_cents=1,
        call_metadata=verified_meta,
    )
    assert native_voice_call_provider_cost_usd(
        call_truncated
    ) == native_voice_fallback_provider_cost_usd(60)
    assert native_voice_call_provider_cost_usd(call_truncated) == Decimal("0.030000")

    # 3. Total simulator-leg cost_cents fallback when per-stage cents absent
    call_total_only = SimpleNamespace(
        duration_seconds=60,
        customer_cost_breakdown=None,
        provider_call_data={},
        stt_cost_cents=0,
        llm_cost_cents=0,
        tts_cost_cents=0,
        cost_cents=7,
        call_metadata=verified_meta,
    )
    assert native_voice_call_provider_cost_usd(call_total_only) == Decimal("0.070000")

    # 4. Duration fallback when simulator cents are absent (10s floor applies)
    call_duration_only = SimpleNamespace(
        duration_seconds=5,
        customer_cost_breakdown=None,
        provider_call_data={},
        stt_cost_cents=None,
        llm_cost_cents=None,
        tts_cost_cents=None,
        cost_cents=None,
    )
    assert native_voice_call_provider_cost_usd(
        call_duration_only
    ) == native_voice_fallback_provider_cost_usd(10)
    assert native_voice_call_provider_cost_usd(call_duration_only) > Decimal("0")

    # 5. Disconnected call with 0 duration bills $0 even if stale cents exist
    call_zero = SimpleNamespace(
        duration_seconds=0,
        customer_cost_breakdown={"stt": {"cost": 3.00}},
        provider_call_data={"vapi": {"costBreakdown": {"stt": 3.00}}},
        stt_cost_cents=5,
        llm_cost_cents=5,
        tts_cost_cents=5,
        cost_cents=15,
    )
    assert native_voice_call_provider_cost_usd(call_zero) == Decimal("0")


def test_native_voice_provider_cost_ignores_customer_cost_breakdown_and_provider_payload():
    """Concurrent client-leg fetches overwrite customer_cost_breakdown and
    provider_call_data with the customer's own voice-agent costs; native voice
    billing must price ONLY the platform simulator leg."""
    from simulate.services.voice_billing import (
        SYSTEM_ENGINE_COSTS_METADATA_KEY,
        native_voice_call_provider_cost_usd,
        native_voice_fallback_provider_cost_usd,
    )

    # Platform simulator leg is $0.05 (1 + 2 + 2 cents) while customer leg is $9.99.
    call_with_customer_costs = SimpleNamespace(
        duration_seconds=60,
        stt_cost_cents=1,
        llm_cost_cents=2,
        tts_cost_cents=2,
        cost_cents=6,
        call_metadata={SYSTEM_ENGINE_COSTS_METADATA_KEY: True},
        customer_cost_cents=999,
        customer_cost_breakdown={
            "stt": {"cost": 3.00},
            "llm": {"cost": 4.99},
            "tts": {"cost": 2.00},
        },
        provider_call_data={
            "vapi": {"costBreakdown": {"stt": 3.00, "llm": 4.99, "tts": 2.00}},
            "bland": {"cost_breakdown": {"stt": 3.00, "llm": 4.99, "tts": 2.00}},
        },
    )
    assert native_voice_call_provider_cost_usd(call_with_customer_costs) == Decimal(
        "0.050000"
    )

    # Even when simulator cent columns are absent, never fall back to customer payloads;
    # fall back to the duration-based simulator component estimate floor ($0.03 for 60s).
    call_without_sim_cents = SimpleNamespace(
        duration_seconds=60,
        stt_cost_cents=0,
        llm_cost_cents=0,
        tts_cost_cents=0,
        cost_cents=0,
        customer_cost_cents=999,
        customer_cost_breakdown={
            "stt": {"cost": 3.00},
            "llm": {"cost": 4.99},
            "tts": {"cost": 2.00},
        },
        provider_call_data={
            "vapi": {"costBreakdown": {"stt": 3.00, "llm": 4.99, "tts": 2.00}},
        },
    )
    assert native_voice_call_provider_cost_usd(
        call_without_sim_cents
    ) == native_voice_fallback_provider_cost_usd(60)


def test_emit_native_voice_model_usage_only_when_v2_per_minute_retired(monkeypatch):
    """Native voice emits rl_environment_model_micros under V2 retirement, never on V1."""
    import sys
    import types
    import uuid
    from datetime import UTC, datetime

    from simulate.services import harness_usage, voice_billing

    emitted = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    call = SimpleNamespace(
        id=uuid.uuid4(),
        started_at=datetime(2026, 4, 1, 12, 0, 0, tzinfo=UTC),
        duration_seconds=120,
        customer_cost_breakdown={
            "stt": {"cost": 0.02},
            "llm": {"cost": 0.05},
            "tts": {"cost": 0.03},
        },
        provider_call_data={},
        stt_cost_cents=2,
        llm_cost_cents=5,
        tts_cost_cents=3,
        cost_cents=10,
        call_metadata={voice_billing.SYSTEM_ENGINE_COSTS_METADATA_KEY: True},
        test_execution=SimpleNamespace(
            run_test=SimpleNamespace(workspace_id=uuid.uuid4())
        ),
    )

    # Case A: V2 catalog with retired voice_sim_minutes -> emits 100,000 micros ($0.10).
    retired_cat = SimpleNamespace(
        usage_rates={
            "rl_environment_model_usd": SimpleNamespace(
                plan_usd={}, usd=Decimal("1"), tiers=()
            )
        }
    )
    pv2_retired = types.ModuleType("ee.cloud.billing.pricing_v2")
    pv2_retired.load_catalog = lambda: retired_cat
    pv2_retired.V2_RETIRED_LEGACY_DIMENSIONS = frozenset({"voice_sim_minutes"})
    consumer_v2 = types.ModuleType("ee.cloud.billing.consumer")
    consumer_v2.org_uses_v2_first = lambda _org_id: True
    billing_pkg = types.ModuleType("ee.cloud.billing")
    billing_pkg.pricing_v2 = pv2_retired
    billing_pkg.consumer = consumer_v2
    # The list price: no plan is read for the made-up organization.
    monkeypatch.delitem(sys.modules, "ee.cloud.billing.billing_v2_views", raising=False)
    cloud_pkg = types.ModuleType("ee.cloud")
    cloud_pkg.billing = billing_pkg

    monkeypatch.setitem(sys.modules, "ee.cloud", cloud_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", billing_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_retired)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.consumer", consumer_v2)
    # Without the plan of an organization the catalog's own rate counts.
    monkeypatch.delitem(sys.modules, "ee.cloud.billing.billing_v2_views", raising=False)

    assert voice_billing.emit_native_voice_model_usage(call, org_id="org-v2") is True
    assert len(emitted) == 1
    assert emitted[0].event_type == "rl_environment_model_micros"
    assert emitted[0].amount == 100_000
    assert emitted[0].event_id == voice_billing.native_voice_model_usage_event_id(call)
    assert emitted[0].properties["call_type"] == "native_voice"

    # Case B: Legacy V1 paid org -> must NOT emit model credits (no double-charging).
    emitted.clear()
    consumer_v2.org_uses_v2_first = lambda _org_id: False
    assert voice_billing.emit_native_voice_model_usage(call, org_id="org-v1") is False
    assert emitted == []

    # Case C: Pre-retirement V2 catalog (voice_sim_minutes still priced > 0) -> no double-charging.
    emitted.clear()
    consumer_v2.org_uses_v2_first = lambda _org_id: True
    active_voice_cat = SimpleNamespace(
        usage_rates={
            "voice_sim_minutes": SimpleNamespace(
                plan_usd={}, usd=Decimal("0.25"), tiers=()
            ),
            "rl_environment_model_usd": SimpleNamespace(
                plan_usd={}, usd=Decimal("1"), tiers=()
            ),
        }
    )
    pv2_retired.load_catalog = lambda: active_voice_cat
    pv2_retired.V2_RETIRED_LEGACY_DIMENSIONS = frozenset()
    assert voice_billing.emit_native_voice_model_usage(call, org_id="org-v2") is False
    assert emitted == []


def test_unmarked_sip_outbound_and_ingested_cents_fall_back_to_duration_floor(
    monkeypatch,
):
    """Cent columns without the system-engine step-4 marker (SIP outbound
    use_customer_account or ALK-ingested caller payloads) must bill strictly
    at the duration floor in native_voice_call_provider_cost_usd,
    emit_native_voice_model_usage, and native_sim_usage."""
    import sys
    import types
    import uuid
    from datetime import UTC, datetime

    from simulate.services import harness_usage, voice_billing
    from simulate.services.alk_simulate_ingestion import is_reserved_call_metadata_key

    assert (
        is_reserved_call_metadata_key(voice_billing.SYSTEM_ENGINE_COSTS_METADATA_KEY)
        is True
    )

    emitted = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    retired_cat = SimpleNamespace(
        usage_rates={
            "rl_environment_model_usd": SimpleNamespace(
                plan_usd={}, usd=Decimal("1"), tiers=()
            )
        }
    )
    pv2_retired = types.ModuleType("ee.cloud.billing.pricing_v2")
    pv2_retired.load_catalog = lambda: retired_cat
    pv2_retired.V2_RETIRED_LEGACY_DIMENSIONS = frozenset({"voice_sim_minutes"})
    consumer_v2 = types.ModuleType("ee.cloud.billing.consumer")
    consumer_v2.org_uses_v2_first = lambda _org_id: True
    billing_pkg = types.ModuleType("ee.cloud.billing")
    billing_pkg.pricing_v2 = pv2_retired
    billing_pkg.consumer = consumer_v2
    cloud_pkg = types.ModuleType("ee.cloud")
    cloud_pkg.billing = billing_pkg

    monkeypatch.setitem(sys.modules, "ee.cloud", cloud_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", billing_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_retired)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.consumer", consumer_v2)

    # 1. SIP outbound (use_customer_account=True): 120s call with $0.23 customer cols, no marker -> $0.06 floor
    outbound_call = SimpleNamespace(
        id=uuid.uuid4(),
        started_at=datetime(2026, 4, 2, 12, 0, 0, tzinfo=UTC),
        duration_seconds=120,
        stt_cost_cents=5,
        llm_cost_cents=10,
        tts_cost_cents=8,
        cost_cents=23,
        call_metadata={"call_direction": "outbound"},
        test_execution=SimpleNamespace(
            run_test=SimpleNamespace(workspace_id=uuid.uuid4())
        ),
    )
    assert voice_billing.native_voice_call_provider_cost_usd(outbound_call) == Decimal(
        "0.060000"
    )
    assert (
        voice_billing.emit_native_voice_model_usage(outbound_call, org_id="org-v2")
        is True
    )
    assert len(emitted) == 1
    assert emitted[0].amount == 60_000

    # 2. ALK-ingested 30s call with caller-supplied $50 (5000c) and non-bool/missing marker -> $0.015 floor
    emitted.clear()
    ingested_call = SimpleNamespace(
        id=uuid.uuid4(),
        started_at=datetime(2026, 4, 2, 12, 5, 0, tzinfo=UTC),
        duration_seconds=30,
        stt_cost_cents=1000,
        llm_cost_cents=2000,
        tts_cost_cents=2000,
        cost_cents=5000,
        call_metadata={voice_billing.SYSTEM_ENGINE_COSTS_METADATA_KEY: "true"},
        test_execution=SimpleNamespace(
            run_test=SimpleNamespace(workspace_id=uuid.uuid4())
        ),
    )
    assert voice_billing.native_voice_call_provider_cost_usd(ingested_call) == Decimal(
        "0.015000"
    )
    assert (
        voice_billing.emit_native_voice_model_usage(ingested_call, org_id="org-v2")
        is True
    )
    assert len(emitted) == 1
    assert emitted[0].amount == 15_000

    # 3. System-engine step-4 positive: 120s call with $0.23 and marker=True -> $0.23
    emitted.clear()
    system_call = SimpleNamespace(
        id=uuid.uuid4(),
        started_at=datetime(2026, 4, 2, 12, 10, 0, tzinfo=UTC),
        duration_seconds=120,
        stt_cost_cents=5,
        llm_cost_cents=10,
        tts_cost_cents=8,
        cost_cents=23,
        call_metadata={voice_billing.SYSTEM_ENGINE_COSTS_METADATA_KEY: True},
        test_execution=SimpleNamespace(
            run_test=SimpleNamespace(workspace_id=uuid.uuid4())
        ),
    )
    assert voice_billing.native_voice_call_provider_cost_usd(system_call) == Decimal(
        "0.230000"
    )
    assert (
        voice_billing.emit_native_voice_model_usage(system_call, org_id="org-v2")
        is True
    )
    assert len(emitted) == 1
    assert emitted[0].amount == 230_000

    # 4. native_sim_usage enforces the exact same marker rule
    fake_rows = [
        ("VOICE", 120, 5, 10, 8, 23, {"call_direction": "outbound"}),
        ("VOICE", 30, 1000, 2000, 2000, 5000, {}),
        (
            "VOICE",
            120,
            5,
            10,
            8,
            23,
            {voice_billing.SYSTEM_ENGINE_COSTS_METADATA_KEY: True},
        ),
    ]
    fake_qs = SimpleNamespace(values_list=lambda *_: fake_rows)
    fake_model = SimpleNamespace(
        SimulationCallType=SimpleNamespace(VOICE="VOICE"),
        no_workspace_objects=SimpleNamespace(filter=lambda **_: fake_qs),
    )
    with patch.object(harness_usage, "CallExecution", fake_model):
        usage = harness_usage.native_sim_usage("exec-marker")
    # $0.06 (outbound floor) + $0.015 (ingested floor) + $0.23 (verified system) = $0.305
    assert usage["rl_environment_model_usd"] == Decimal("0.305000")


def test_emit_native_voice_model_usage_logs_warning_on_catalog_load_error(
    monkeypatch, caplog
):
    """Catalog load errors emit no model event, return False, and log warnings."""
    import logging
    import sys
    import types
    import uuid
    from datetime import UTC, datetime

    from simulate.services import harness_usage, voice_billing

    emitted = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    class _FakeCatalogError(Exception):
        pass

    def _broken_catalog():
        raise _FakeCatalogError("broken catalog")

    pv2_broken = types.ModuleType("ee.cloud.billing.pricing_v2")
    pv2_broken.CatalogError = _FakeCatalogError
    pv2_broken.load_catalog = _broken_catalog
    consumer_v2 = types.ModuleType("ee.cloud.billing.consumer")
    consumer_v2.org_uses_v2_first = lambda _org_id: True
    billing_pkg = types.ModuleType("ee.cloud.billing")
    billing_pkg.pricing_v2 = pv2_broken
    billing_pkg.consumer = consumer_v2
    cloud_pkg = types.ModuleType("ee.cloud")
    cloud_pkg.billing = billing_pkg

    monkeypatch.setitem(sys.modules, "ee.cloud", cloud_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", billing_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_broken)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.consumer", consumer_v2)

    call = SimpleNamespace(
        id=uuid.uuid4(),
        started_at=datetime(2026, 4, 2, 12, 0, 0, tzinfo=UTC),
        duration_seconds=60,
        call_metadata={voice_billing.SYSTEM_ENGINE_COSTS_METADATA_KEY: True},
    )
    with caplog.at_level(logging.WARNING):
        assert (
            voice_billing.emit_native_voice_model_usage(call, org_id="org-v2") is False
        )

    assert emitted == []
    assert any("v2_pricing_catalog_load_failed" in r.message for r in caplog.records)
    assert any(
        "native_voice_model_usage_not_emitted" in r.message for r in caplog.records
    )
