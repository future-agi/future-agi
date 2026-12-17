"""A Skills model's token price is the schedule row in force now.

The litellm package table is set to the 2026 rates for each key, so the
result does not depend on the installed package.
"""

from datetime import UTC, datetime
from decimal import Decimal

import litellm
import pytest

from model_hub.services.skills_hub.v11.model_calls import _model_spec

LAST_2026 = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)
MODEL = "gemini/gemini-3.7-flash"


@pytest.fixture
def verified_at_2026_package_rates(settings, monkeypatch):
    settings.SKILLS_VERIFIED_MODELS = [MODEL]
    monkeypatch.setitem(
        litellm.model_cost,
        MODEL,
        {
            "input_cost_per_token": 7.5e-07,
            "output_cost_per_token": 3.75e-06,
            "cache_read_input_token_cost": 7.5e-08,
            "litellm_provider": "gemini",
            "mode": "chat",
            "max_input_tokens": 1_048_576,
            "supports_function_calling": True,
        },
    )


def _at(monkeypatch, instant):
    from agentic_eval.core_evals.run_prompt import model_pricing

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: instant, raising=False)


@pytest.mark.usefixtures("verified_at_2026_package_rates")
def test_scheduled_model_is_priced_at_the_row_in_force_now(monkeypatch):
    _at(monkeypatch, LAST_2026)
    before = _model_spec(MODEL)
    _at(monkeypatch, FIRST_2027)
    after = _model_spec(MODEL)

    assert (before["input_price"], before["output_price"]) == (
        Decimal("7.5E-7"),
        Decimal("0.00000375"),
    )
    assert (after["input_price"], after["output_price"]) == (
        Decimal("0.0000015"),
        Decimal("0.0000075"),
    )
    # The pricing fingerprint names the prices it was computed from.
    assert after["pricing_source"] != before["pricing_source"]
