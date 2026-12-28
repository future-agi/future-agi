"""evaluate_with_agent's credits are priced at the instant their event is dated."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("ee.usage.services.emitter")

from agentic_eval.core_evals.fi_utils.token_count_helper import (  # noqa: E402
    calculate_total_cost,
)
from agentic_eval.core_evals.run_prompt import model_pricing  # noqa: E402
from ai_tools.tools.evaluations import evaluate_with_agent  # noqa: E402

MODEL = "gemini/gemini-3.7-flash"
TOKENS = {"prompt_tokens": 1_000_000, "completion_tokens": 200_000}
AFTER_THE_CHANGE = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)
BEFORE_THE_CHANGE = datetime(2026, 12, 31, 23, 0, 0, tzinfo=UTC)


def test_the_price_instant_is_the_events_timestamp(monkeypatch):
    # The pricing clock reads after the price change while the wall clock is
    # held before it, so a second read of the time would land on the other
    # side of the change from the first.
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: AFTER_THE_CHANGE)
    monkeypatch.setattr(evaluate_with_agent.timezone, "now", lambda: BEFORE_THE_CHANGE)
    events = []
    with (
        patch("ee.usage.services.emitter.emit", side_effect=events.append),
        patch(
            "ee.usage.services.config.BillingConfig.get",
            return_value=SimpleNamespace(calculate_ai_credits=lambda usd: usd),
        ),
    ):
        evaluate_with_agent._charge_ai_credits(
            SimpleNamespace(organization_id="org-1"),
            SimpleNamespace(source_id="span-1", input_scope="span"),
            [{"model": MODEL, **TOKENS, "total_tokens": sum(TOKENS.values())}],
        )

    (event,) = events
    assert event.timestamp == BEFORE_THE_CHANGE
    expected = calculate_total_cost(MODEL, dict(TOKENS), at=BEFORE_THE_CHANGE)
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(
        expected["total_cost"]
    )


def test_a_held_price_stays_after_the_change(settings, monkeypatch):
    settings.PLATFORM_AI_PRICES_AT = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
    monkeypatch.setattr(evaluate_with_agent.timezone, "now", lambda: AFTER_THE_CHANGE)
    events = []
    with (
        patch("ee.usage.services.emitter.emit", side_effect=events.append),
        patch(
            "ee.usage.services.config.BillingConfig.get",
            return_value=SimpleNamespace(calculate_ai_credits=lambda usd: usd),
        ),
    ):
        evaluate_with_agent._charge_ai_credits(
            SimpleNamespace(organization_id="org-1"),
            SimpleNamespace(source_id="span-1", input_scope="span"),
            [{"model": MODEL, **TOKENS, "total_tokens": sum(TOKENS.values())}],
        )

    (event,) = events
    assert event.timestamp == AFTER_THE_CHANGE
    before = calculate_total_cost(MODEL, dict(TOKENS), at=BEFORE_THE_CHANGE)
    after = calculate_total_cost(MODEL, dict(TOKENS), at=AFTER_THE_CHANGE)
    assert before["total_cost"] < after["total_cost"]
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(
        before["total_cost"]
    )
