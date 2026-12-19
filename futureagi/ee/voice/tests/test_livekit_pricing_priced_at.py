"""A LiveKit call's model tokens are priced at the call's start.

The litellm package table is set to the 2026 rates for each key the tests use,
so the result does not depend on the installed package. The pricing clock is
held at the last second of 2026. 1M input and 100k output tokens of Gemini 3.7
Flash cost $1.125 at the 2026 rates and $2.25 at the 2027 rates.
"""

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import litellm
import pytest

from ee.voice.services.livekit.pricing import calculate_llm_cost
from ee.voice.services.livekit.service import PROVIDER_KEY
from ee.voice.tests.test_livekit_service import (
    livekit_service as livekit_service,
)

LAST_2026 = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)
COST_2026 = Decimal("1.125")
COST_2027 = Decimal("2.25")
PACKAGE_ROW_2026 = {
    "input_cost_per_token": 7.5e-07,
    "output_cost_per_token": 3.75e-06,
    "cache_read_input_token_cost": 7.5e-08,
    "litellm_provider": "gemini",
    "mode": "chat",
}


def _package_cost_per_token(*, model, prompt_tokens, completion_tokens):
    row = litellm.model_cost[model]
    return (
        prompt_tokens * row["input_cost_per_token"],
        completion_tokens * row["output_cost_per_token"],
    )


@pytest.fixture(autouse=True)
def package_and_clock_in_2026(monkeypatch):
    from agentic_eval.core_evals.run_prompt import model_pricing

    for key in ("gemini/gemini-3.7-flash", "openrouter/google/gemini-3.7-flash"):
        monkeypatch.setitem(litellm.model_cost, key, dict(PACKAGE_ROW_2026))
    # The package's own rate, read from the table above: litellm's
    # cost_per_token does not map every reseller id from the table alone.
    monkeypatch.setattr("litellm.cost_per_token", _package_cost_per_token)
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: LAST_2026, raising=False)


@pytest.mark.unit
def test_scheduled_model_is_priced_at_the_instant_given():
    assert calculate_llm_cost(
        1_000_000, 100_000, "gemini/gemini-3.7-flash", at=FIRST_2027
    ) == pytest.approx(COST_2027)
    assert calculate_llm_cost(
        1_000_000, 100_000, "gemini/gemini-3.7-flash", at=LAST_2026
    ) == pytest.approx(COST_2026)


@pytest.mark.unit
def test_reseller_model_keeps_the_package_rate():
    assert calculate_llm_cost(
        1_000_000, 100_000, "openrouter/google/gemini-3.7-flash", at=FIRST_2027
    ) == pytest.approx(COST_2026)


def _call_data(**times):
    call_data = MagicMock()
    call_data.raw_log = {
        PROVIDER_KEY: {
            "usage": {
                "llm": {"prompt_tokens": 1_000_000, "completion_tokens": 100_000},
                "models": {"llm": "gemini/gemini-3.7-flash"},
            }
        }
    }
    call_data.started_at = times.get("started_at")
    call_data.created_at = times.get("created_at")
    return call_data


@pytest.mark.unit
@pytest.mark.parametrize(
    "times",
    [
        pytest.param({"started_at": "2027-01-01T00:00:00Z"}, id="started_at"),
        pytest.param({"started_at": "2027-01-01T00:00:00+00:00"}, id="offset"),
        pytest.param({"started_at": "2027-01-01T00:00:00"}, id="naive-read-as-utc"),
        pytest.param(
            {"started_at": None, "created_at": "2027-01-01T00:00:00Z"},
            id="created_at-when-no-start",
        ),
    ],
)
def test_customer_metrics_price_the_call_at_its_start(livekit_service, times):
    result = livekit_service.get_customer_metrics(_call_data(**times))
    assert result.cost_breakdown["llm"]["cost"] == pytest.approx(float(COST_2027))


@pytest.mark.unit
def test_customer_metrics_without_a_usable_start_use_the_clock(
    livekit_service, monkeypatch
):
    from agentic_eval.core_evals.run_prompt import model_pricing

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: FIRST_2027, raising=False)
    result = livekit_service.get_customer_metrics(_call_data(started_at="not a time"))
    assert result.cost_breakdown["llm"]["cost"] == pytest.approx(float(COST_2027))


@pytest.mark.unit
def test_call_started_in_2026_keeps_the_2026_rate_after_midnight(
    livekit_service, monkeypatch
):
    from agentic_eval.core_evals.run_prompt import model_pricing

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: FIRST_2027, raising=False)
    result = livekit_service.get_customer_metrics(
        _call_data(started_at="2026-12-31T23:59:59Z")
    )
    assert result.cost_breakdown["llm"]["cost"] == pytest.approx(float(COST_2026))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("started_at", "clock", "cost"),
    [
        pytest.param(LAST_2026, FIRST_2027, COST_2026, id="extracted-after-midnight"),
        pytest.param(FIRST_2027, LAST_2026, COST_2027, id="started-in-2027"),
    ],
)
async def test_cost_extraction_prices_the_call_at_its_start(
    livekit_service, monkeypatch, started_at, clock, cost
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agentic_eval.core_evals.run_prompt import model_pricing
    from simulate.models.test_execution import CallExecution

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: clock, raising=False)
    call = SimpleNamespace(
        provider_call_data={
            PROVIDER_KEY: {"usage": _call_data().raw_log[PROVIDER_KEY]["usage"]}
        },
        duration_seconds=0.0,
        started_at=started_at,
        created_at=None,
    )
    monkeypatch.setattr(CallExecution.objects, "aget", AsyncMock(return_value=call))
    result = await livekit_service.extract_costs("call-id")
    assert result.llm == pytest.approx(float(cost))
