"""A platform voice call is billed what its engine measured, not a sum of
amounts each rounded to a whole cent, and its run page shows the same."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.utils import timezone
from temporalio.testing import ActivityEnvironment

from simulate.models.test_execution import CallExecution
from simulate.semantics import CallType
from simulate.services import harness_usage, voice_billing
from simulate.services.alk_simulate_ingestion import is_reserved_call_metadata_key
from simulate.temporal.types.activities import (
    DeductCostInput,
    FetchAndPersistCallResultInput,
)
from simulate.tests.test_chat_completion_charge_atomicity import _make_chat_call

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db(transaction=True),
    pytest.mark.requires_ee,
]

EXACT_KEY = "system_engine_cost_micros"


@pytest.fixture
def model_events(monkeypatch):
    """The model cost events of an organization on Pricing V2."""
    events = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(
        voice_billing, "is_voice_per_minute_retired", lambda org_id=None: True
    )
    return SimpleNamespace(
        micros=lambda: [
            e.amount for e in events if e.event_type == "rl_environment_model_micros"
        ]
    )


@pytest.fixture
def voice_call(organization, workspace):
    call = _make_chat_call(organization, workspace)
    CallExecution.objects.filter(id=call.id).update(
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        started_at=timezone.now() - timedelta(minutes=2),
        duration_seconds=60,
    )
    call.refresh_from_db()
    return call


def _finish(call, *, call_type=CallType.INBOUND, **costs):
    """The worker's step that fetches the call and stores its costs."""
    from ee.voice.services.types.voice import CostBreakdown, RecordingUrls
    from ee.voice.temporal.activities import voice_large

    manager = MagicMock()
    manager.fetch_and_store_call_data = AsyncMock(return_value=(4, True, True))
    manager.extract_and_persist_recordings = AsyncMock(return_value=RecordingUrls())
    manager.extract_costs = AsyncMock(return_value=CostBreakdown(**costs))
    with patch(
        "ee.voice.services.voice_service_manager.VoiceServiceManager",
        return_value=manager,
    ):
        result = asyncio.run(
            ActivityEnvironment().run(
                voice_large.fetch_and_persist_call_result,
                FetchAndPersistCallResultInput(
                    call_id=str(call.id),
                    provider_call_id="provider-call",
                    status="COMPLETED",
                    provider="vapi",
                    client_provider="vapi",
                    call_type=call_type,
                    provider_config={"api_key": "customer-key"},
                ),
            )
        )
    assert result.success is True, result.error
    call.refresh_from_db()


def _charge(call):
    from ee.voice.temporal.activities import voice_large

    org_id = str(call.test_execution.run_test.organization_id)
    asyncio.run(
        ActivityEnvironment().run(
            voice_large.deduct_call_cost,
            DeductCostInput(call_id=str(call.id), org_id=org_id, cost=0),
        )
    )


def _run_page_usd(call):
    usage = harness_usage.native_sim_usage(call.test_execution_id)
    return usage["rl_environment_model_usd"]


@pytest.mark.parametrize(
    ("stt", "llm", "tts", "micros"),
    [
        pytest.param(0.006, 0.015, 0.015, 36_000, id="rounded-up-to-5-cents"),
        pytest.param(0.0077, 0.014, 0.014, 35_700, id="rounded-down-to-3-cents"),
        pytest.param(0.0041234, 0.0301234, 0.0101234, 44_370, id="rounded-once"),
    ],
)
def test_the_exact_cost_is_billed_and_shown(
    voice_call, model_events, stt, llm, tts, micros
):
    # The total also holds the telephone line, which is not a model cost.
    _finish(voice_call, stt=stt, llm=llm, tts=tts, transport=0.05, total=0.0999)
    _charge(voice_call)

    assert model_events.micros() == [micros]
    assert _run_page_usd(voice_call) == Decimal(micros) / 1_000_000


def test_an_engine_that_reports_only_a_total_is_billed_that_total(
    voice_call, model_events
):
    _finish(voice_call, total=0.0444)
    _charge(voice_call)

    assert model_events.micros() == [44_400]
    assert _run_page_usd(voice_call) == Decimal("0.0444")


def test_a_call_finished_before_the_exact_cost_was_kept_uses_its_cents(
    voice_call, model_events
):
    _finish(voice_call, stt=0.006, llm=0.015, tts=0.015, total=0.036)
    voice_call.call_metadata.pop(EXACT_KEY, None)
    voice_call.save(update_fields=["call_metadata"])
    cents = (
        voice_call.stt_cost_cents
        + voice_call.llm_cost_cents
        + voice_call.tts_cost_cents
    )
    _charge(voice_call)

    assert model_events.micros() == [cents * 10_000]
    assert _run_page_usd(voice_call) == Decimal(cents) / 100


def test_a_cost_below_the_estimate_for_the_duration_is_billed_as_the_estimate(
    voice_call, model_events
):
    _finish(voice_call, stt=0.001, llm=0.002, tts=0.001, total=0.004)
    _charge(voice_call)

    assert model_events.micros() == [30_000]


def test_the_exact_cost_goes_when_the_costs_are_the_customers_own(
    voice_call, model_events
):
    _finish(voice_call, stt=0.02, llm=0.05, tts=0.03, total=0.1)
    _finish(
        voice_call, call_type=CallType.OUTBOUND, stt=1.0, llm=1.0, tts=1.0, total=3.0
    )
    assert EXACT_KEY not in voice_call.call_metadata
    _charge(voice_call)

    assert model_events.micros() == [30_000]


def test_a_rerun_starts_without_the_earlier_exact_cost(voice_call):
    _finish(voice_call, stt=0.02, llm=0.05, tts=0.03, total=0.1)
    assert voice_call.call_metadata[EXACT_KEY] == 100_000
    voice_call.reset_to_default()
    voice_call.refresh_from_db()
    assert EXACT_KEY not in voice_call.call_metadata


def test_a_caller_cannot_set_the_exact_cost():
    assert is_reserved_call_metadata_key(EXACT_KEY) is True
    unverified = SimpleNamespace(
        duration_seconds=60, call_metadata={EXACT_KEY: 50_000_000}
    )
    assert voice_billing.native_voice_call_provider_cost_usd(unverified) == Decimal(
        "0.03"
    )
