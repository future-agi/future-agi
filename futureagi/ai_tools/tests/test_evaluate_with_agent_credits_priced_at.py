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


def test_the_price_instant_is_the_events_timestamp(monkeypatch):
    # The pricing clock reads after the price change while the wall clock is
    # still before it, so a second read of the time would land on the other
    # side of the change from the first.
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: AFTER_THE_CHANGE)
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
    timestamp = event.timestamp
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    expected = calculate_total_cost(MODEL, dict(TOKENS), at=timestamp)["total_cost"]
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(expected)
    assert timestamp.tzinfo is not None and event.timestamp.utcoffset() is not None
