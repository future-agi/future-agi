"""The Turing client keeps an unknown price unknown instead of adding it as 0."""

from types import SimpleNamespace

import pytest

pytest.importorskip("ee.turing.client")

from ee.turing.client import TuringClient  # noqa: E402

UNKNOWN = {
    "total_cost": None,
    "prompt_cost": None,
    "completion_cost": None,
    "pricing_source": "unknown",
}
PRICED = {"total_cost": 0.5, "prompt_cost": 0.2, "completion_cost": 0.3}


def _llm(cost):
    return SimpleNamespace(token_usage={"prompt_tokens": 1}, cost=cost)


@pytest.mark.unit
def test_an_unknown_price_makes_the_accumulated_cost_unknown():
    client = TuringClient()
    client._accumulate_usage(_llm(dict(UNKNOWN)))
    assert client.cost["total_cost"] is None
    assert client.cost["prompt_cost"] is None
    assert client.cost["completion_cost"] is None
    assert client.cost["pricing_source"] == "unknown"


@pytest.mark.unit
@pytest.mark.parametrize("unknown_first", [True, False])
def test_the_cost_stays_unknown_whatever_order_the_calls_come_in(unknown_first):
    client = TuringClient()
    calls = [dict(UNKNOWN), dict(PRICED)]
    for cost in calls if unknown_first else reversed(calls):
        client._accumulate_usage(_llm(cost))
    assert client.cost["total_cost"] is None
    assert client.cost["pricing_source"] == "unknown"


@pytest.mark.unit
def test_known_prices_still_add_up_and_carry_no_source():
    client = TuringClient()
    client._accumulate_usage(_llm(dict(PRICED)))
    client._accumulate_usage(_llm(dict(PRICED)))
    assert client.cost["total_cost"] == pytest.approx(1.0)
    assert client.cost["prompt_cost"] == pytest.approx(0.4)
    assert "pricing_source" not in client.cost


@pytest.mark.unit
def test_a_call_that_reports_no_cost_is_not_an_unknown_price():
    client = TuringClient()
    client._accumulate_usage(_llm(None))
    assert client.cost["total_cost"] == 0.0
    assert "pricing_source" not in client.cost
