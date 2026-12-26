"""A VAPI call whose model cost we compute is priced at the call's start.

When VAPI reports cost 0 with token counts, the fallback prices the tokens
itself. The litellm package table is set to the 2026 rates, so the result does
not depend on the installed package. 1M input and 100k output tokens of Gemini
3.7 Flash cost $1.125 at the 2026 rates and $2.25 at the 2027 rates.
"""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import litellm
import pytest

LAST_2026 = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)
COST_2026 = Decimal("1.125")
COST_2027 = Decimal("2.25")
COSTS = [
    {
        "type": "model",
        "cost": 0,
        "promptTokens": 1_000_000,
        "completionTokens": 100_000,
        "model": {"model": "gemini/gemini-3.7-flash"},
    }
]
CASES = [
    pytest.param(
        "2026-12-31T23:59:59Z", FIRST_2027, COST_2026, id="read-after-midnight"
    ),
    pytest.param("2027-01-01T00:00:00Z", LAST_2026, COST_2027, id="started-in-2027"),
]


@pytest.fixture
def vapi_service():
    from ee.voice.services.vapi_service import VapiService

    return VapiService(api_key="test-key")


@pytest.fixture(autouse=True)
def package_table_in_2026(monkeypatch):
    monkeypatch.setitem(
        litellm.model_cost,
        "gemini/gemini-3.7-flash",
        {
            "input_cost_per_token": 7.5e-07,
            "output_cost_per_token": 3.75e-06,
            "cache_read_input_token_cost": 7.5e-08,
            "litellm_provider": "gemini",
            "mode": "chat",
        },
    )


def _clock(monkeypatch, instant):
    from agentic_eval.core_evals.run_prompt import model_pricing

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: instant, raising=False)


@pytest.mark.unit
@pytest.mark.parametrize(("started_at", "clock", "cost"), CASES)
def test_customer_metrics_price_the_fallback_at_the_call_start(
    vapi_service, monkeypatch, started_at, clock, cost
):
    _clock(monkeypatch, clock)
    call_data = SimpleNamespace(
        performance_metrics={},
        raw_log={"vapi": {"costs": COSTS}},
        started_at=started_at,
        created_at=None,
    )
    result = vapi_service.get_customer_metrics(call_data)
    assert result.cost_breakdown["llm"]["cost"] == pytest.approx(float(cost))


@pytest.mark.unit
@pytest.mark.parametrize(("started_at", "clock", "cost"), CASES)
def test_stored_provider_data_prices_the_fallback_at_the_call_start(
    vapi_service, monkeypatch, started_at, clock, cost
):
    _clock(monkeypatch, clock)
    result = vapi_service.build_customer_metrics_from_provider_data(
        {"costs": COSTS, "startedAt": started_at}
    )
    assert result.cost_breakdown["llm"]["cost"] == pytest.approx(float(cost))


@pytest.mark.unit
def test_stored_provider_data_without_a_start_uses_its_creation(
    vapi_service, monkeypatch
):
    _clock(monkeypatch, FIRST_2027)
    result = vapi_service.build_customer_metrics_from_provider_data(
        {"costs": COSTS, "createdAt": "2026-12-31T23:59:59Z"}
    )
    assert result.cost_breakdown["llm"]["cost"] == pytest.approx(float(COST_2026))
