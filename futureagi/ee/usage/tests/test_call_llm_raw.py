"""call_llm_raw contract: parse the x-agentcc-cost header when present; a
missing/malformed header yields 0.0 without raising."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest


@pytest.fixture(autouse=True, params=["licensed", "cloud"])
def gateway_credentials(request, settings):
    settings.EE_LICENSE_KEY = "fixture-license" if request.param == "licensed" else ""
    settings.AGENTCC_INTERNAL_API_KEY = (
        "fixture-internal-key" if request.param == "cloud" else ""
    )


def _raw(headers):
    raw = MagicMock()
    raw.headers = headers
    raw.parse.return_value = MagicMock(name="parsed_response")
    return raw


def test_captures_cost_header():
    from ee.usage.services.gateway_llm_client import call_llm_raw

    client = MagicMock()
    raw = _raw({"x-agentcc-cost": "0.0123"})
    client.chat.completions.with_raw_response.create.return_value = raw

    result = call_llm_raw(client, model="m", messages=[])

    assert result.response is raw.parse.return_value
    assert result.cost_usd == 0.0123


HELD = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)


@pytest.mark.parametrize(
    ("model", "now", "held", "expected"),
    [
        ("vertex_ai/gemini-3.6-flash", datetime(2027, 1, 2, tzinfo=UTC), HELD, 0.02),
        ("vertex_ai/gemini-3.6-flash", datetime(2027, 1, 2, tzinfo=UTC), None, 0.04),
        ("vertex_ai/gemini-3.6-flash", datetime(2026, 12, 24, tzinfo=UTC), HELD, 0.04),
        ("gpt-4o-mini", datetime(2027, 1, 2, tzinfo=UTC), HELD, 0.04),
        ("no-such-model", datetime(2027, 1, 2, tzinfo=UTC), HELD, 0.04),
    ],
    ids=["held", "not-held", "before-the-step", "no-step", "not-in-the-catalogue"],
)
def test_the_gateways_cost_is_brought_back_to_the_held_prices(
    settings, monkeypatch, model, now, held, expected
):
    """The Error Feed scanner bills this cost. The gateway doubles its price for
    Gemini 3.6 Flash on 1 January 2027; PLATFORM_AI_PRICES_AT keeps ours."""
    from agentic_eval.core_evals.run_prompt import model_pricing
    from ee.usage.services.gateway_llm_client import call_llm_raw

    settings.PLATFORM_AI_PRICES_AT = held
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: now)
    client = MagicMock()
    client.chat.completions.with_raw_response.create.return_value = _raw(
        {"x-agentcc-cost": "0.04"}
    )

    cost = call_llm_raw(client, model=model, messages=[]).cost_usd

    assert cost == pytest.approx(expected)


def test_malformed_cost_header_is_zero():
    from ee.usage.services.gateway_llm_client import call_llm_raw

    client = MagicMock()
    client.chat.completions.with_raw_response.create.return_value = _raw(
        {"x-agentcc-cost": "not-a-float"}
    )
    # Malformed header is swallowed (never raises) and bills nothing.
    assert call_llm_raw(client, model="m", messages=[]).cost_usd == 0.0


def test_missing_header_is_zero():
    from ee.usage.services.gateway_llm_client import call_llm_raw

    client = MagicMock()
    client.chat.completions.with_raw_response.create.return_value = _raw(None)
    assert call_llm_raw(client, model="m", messages=[]).cost_usd == 0.0
