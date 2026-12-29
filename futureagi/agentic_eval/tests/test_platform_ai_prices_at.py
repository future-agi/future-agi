"""PLATFORM_AI_PRICES_AT: the platform's own AI features keep one day's prices.

Gemini 3.6, 3.7 and 3.8 Flash cost twice as much from 1 January 2027 in
``price_schedule.json``. On Cloud the features that charge model cost stay at
the price of 31 December 2026 unless somebody sets something else. Trace costs
and the price list follow the schedule either way.
"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from django.core.exceptions import ImproperlyConfigured

from agentic_eval.core.llm import llm as llm_module
from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt import model_pricing
from simulate.services.harness_usage import _authoring_stage_record
from tfc.settings.settings import _platform_ai_prices_at

pytestmark = pytest.mark.unit

HELD = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
IN_2026 = datetime(2026, 12, 24, tzinfo=UTC)
IN_2027 = datetime(2027, 1, 2, tzinfo=UTC)
MODEL = "vertex_ai/gemini-3.7-flash"
MILLION_IN = {"prompt_tokens": 1_000_000, "completion_tokens": 0}


@pytest.mark.parametrize(
    ("value", "cloud", "expected"),
    [
        (None, True, HELD),
        ("", True, HELD),
        (" ", True, HELD),
        ("current", True, None),
        ("Current ", True, None),
        ("2027-03-31T23:59:59Z", True, datetime(2027, 3, 31, 23, 59, 59, tzinfo=UTC)),
        (None, False, None),
        ("", False, None),
        ("2026-12-31T23:59:59+00:00", False, HELD),
    ],
)
def test_cloud_holds_the_prices_of_2026_unless_told_otherwise(value, cloud, expected):
    env = {} if value is None else {"PLATFORM_AI_PRICES_AT": value}
    assert _platform_ai_prices_at(env, cloud=cloud) == expected


@pytest.mark.parametrize("value", ["2026-12-31", "tomorrow", "true"])
def test_an_unreadable_value_stops_the_start(value):
    with pytest.raises(ImproperlyConfigured, match="^PLATFORM_AI_PRICES_AT "):
        _platform_ai_prices_at({"PLATFORM_AI_PRICES_AT": value}, cloud=True)


def _llm_cost():
    llm = llm_module.LLM.__new__(llm_module.LLM)
    llm.model_name = MODEL
    llm.cost = {"total_cost": 0, "prompt_cost": 0, "completion_cost": 0}
    llm.token_usage = {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0}
    llm._record_call(
        SimpleNamespace(usage=SimpleNamespace(**MILLION_IN, total_tokens=10**6))
    )
    return llm.cost["total_cost"]


def _build_cost(at=None):
    stage = {"stage": "build", "models": [MODEL], "tokens_in": 1_000_000}
    return _authoring_stage_record(stage, at=at)["cost_usd"]


@pytest.fixture
def priced(settings, monkeypatch):
    monkeypatch.setattr(
        "simulate.services.harness_usage.rl_environment_credits_for_usd",
        lambda usd: float(usd) * 100,
    )

    def set_to(now, held):
        settings.PLATFORM_AI_PRICES_AT = held
        monkeypatch.setattr(model_pricing, "_utcnow", lambda: now)

    return set_to


@pytest.mark.parametrize(
    ("now", "held", "expected"),
    [(IN_2026, HELD, 0.75), (IN_2027, HELD, 0.75), (IN_2027, None, 1.5)],
    ids=["december", "january-held", "january-current"],
)
def test_what_our_own_features_charge(priced, now, held, expected):
    priced(now, held)
    assert _llm_cost() == expected
    assert _build_cost() == expected
    assert _build_cost(at=now) == expected


def test_everything_else_follows_the_schedule(priced):
    priced(IN_2027, HELD)
    assert calculate_total_cost(MODEL, MILLION_IN)["total_cost"] == 1.5
    assert calculate_total_cost(MODEL, MILLION_IN, at=IN_2026)["total_cost"] == 0.75
    assert model_pricing.scheduled_rates(MODEL)["input_cost_per_token"] == 1.5e-06


def test_a_step_moves_every_rate_of_a_model_alike():
    """platform_model_cost brings a gateway cost back without the call's tokens;
    that is exact only while this holds."""
    for key, rows in model_pricing._PRICE_SCHEDULE.items():
        for (_, before), (_, after) in zip(rows, rows[1:], strict=False):
            steps = [
                after[field] / before[field]
                for _, field in model_pricing._PER_1M_FROM_ROW
            ]
            assert steps == pytest.approx([steps[0]] * len(steps)), key


@pytest.mark.parametrize(
    "model",
    [
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.0-flash",
        "gemini-2.0-flash-lite",
        "google/gemini-2.5-pro",
        "gemini/gemini-2.5-pro",
        "vertex/gemini-2.5-pro",
        "vertex_ai/gemini-2.0-flash",
        "openrouter/google/gemini-2.5-flash",
    ],
)
def test_a_model_that_leaves_per_character_pricing_keeps_its_charge(
    settings, monkeypatch, model
):
    settings.PLATFORM_AI_PRICES_AT = HELD
    charged = []
    for month in (1, 2):
        monkeypatch.setattr(
            model_pricing, "_utcnow", lambda m=month: datetime(2027, m, 2, tzinfo=UTC)
        )
        charged.append(model_pricing.platform_model_cost(model, 0.25))
    assert charged == [0.25, 0.25]


@pytest.mark.parametrize(
    ("model", "factor"),
    [
        ("gemini-2.5-pro", 0.5),
        ("gemini/gemini-2.5-pro", 0.5),
        ("google/gemini-2.5-pro", 0.5),
        ("vertex/gemini-2.5-pro", 1.0),
        ("openrouter/google/gemini-2.5-pro", 1.0),
    ],
)
def test_a_later_row_of_such_a_model_is_held_like_any_other(
    settings, monkeypatch, model, factor
):
    """A step on a model that priced by the character until its token prices
    began, under the names that take the row and two that do not."""
    base = model_pricing._catalogue_pricing("gemini-2.5-pro")[1]
    rates = {
        row_field: base.get(field, 1.0) / 1_000_000
        for field, row_field in model_pricing._PER_1M_FROM_ROW
    }
    monkeypatch.setitem(
        model_pricing._PRICE_SCHEDULE,
        "gemini/gemini-2.5-pro",
        (
            (datetime(2026, 1, 1, tzinfo=UTC), rates),
            (
                datetime(2027, 3, 1, tzinfo=UTC),
                {field: 2 * rate for field, rate in rates.items()},
            ),
        ),
    )
    settings.PLATFORM_AI_PRICES_AT = HELD
    monkeypatch.setattr(
        model_pricing, "_utcnow", lambda: datetime(2027, 3, 2, tzinfo=UTC)
    )

    assert model_pricing.platform_model_cost(model, 0.25) == pytest.approx(
        0.25 * factor
    )
    assert "input_per_1k_characters" in model_pricing.get_model_pricing(model, at=HELD)
