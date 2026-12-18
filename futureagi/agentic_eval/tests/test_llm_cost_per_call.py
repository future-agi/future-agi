"""The shared LLM class prices each call's usage once, when the call happens.

The running usage is never priced again: a call keeps the rate in force when
it happened, and the model it ran on.
"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from agentic_eval.core.llm import llm as llm_module
from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt import model_pricing

MODEL = "gemini/gemini-3.7-flash"
OTHER_MODEL = "gpt-4o-mini"
DECEMBER = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
JANUARY = datetime(2027, 1, 1, 0, 1, tzinfo=UTC)
FIRST = {"prompt_tokens": 1_000_000, "completion_tokens": 200_000}
SECOND = {"prompt_tokens": 300_000, "completion_tokens": 400_000}


def _llm():
    llm = llm_module.LLM.__new__(llm_module.LLM)
    llm.model_name = MODEL
    llm.is_judge = False
    llm.cost = {"total_cost": 0, "prompt_cost": 0, "completion_cost": 0}
    llm.token_usage = {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0}
    return llm


def _response(tokens):
    usage = SimpleNamespace(
        total_tokens=tokens["prompt_tokens"] + tokens["completion_tokens"], **tokens
    )
    return SimpleNamespace(usage=usage, _hidden_params={})


def _price(model, tokens, at):
    return calculate_total_cost(model, dict(tokens), at=at)["total_cost"]


@pytest.fixture
def clock(monkeypatch):
    now = {"at": DECEMBER}
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: now["at"])
    return now


def _call(llm, tokens, *, stream=False, model_name=None):
    response = _response(tokens)
    llm._update_token_usage(response)
    if stream:
        llm._update_cost()
    else:
        llm._update_cost(response, model_name=model_name)


@pytest.mark.parametrize("stream", [False, True], ids=["response", "stream"])
def test_calls_either_side_of_a_price_change_keep_their_own_rates(clock, stream):
    llm = _llm()
    _call(llm, FIRST, stream=stream)
    clock["at"] = JANUARY
    _call(llm, SECOND, stream=stream)

    assert llm.cost["total_cost"] == pytest.approx(
        _price(MODEL, FIRST, DECEMBER) + _price(MODEL, SECOND, JANUARY)
    )
    assert _price(MODEL, FIRST, DECEMBER) != _price(MODEL, FIRST, JANUARY)


def test_a_judge_sharing_the_counters_prices_only_its_own_call(clock):
    llm = _llm()
    _call(llm, FIRST)
    clock["at"] = JANUARY
    _call(llm.as_judge(), SECOND)

    assert llm.cost["total_cost"] == pytest.approx(
        _price(MODEL, FIRST, DECEMBER) + _price(MODEL, SECOND, JANUARY)
    )


def test_each_call_is_priced_at_the_model_it_ran_on(clock):
    llm = _llm()
    _call(llm, FIRST, model_name=OTHER_MODEL)
    _call(llm, SECOND)

    assert llm.cost["total_cost"] == pytest.approx(
        _price(OTHER_MODEL, FIRST, DECEMBER) + _price(MODEL, SECOND, DECEMBER)
    )
    assert _price(OTHER_MODEL, FIRST, DECEMBER) != _price(MODEL, FIRST, DECEMBER)
    assert llm.cost["prompt_cost"] + llm.cost["completion_cost"] == pytest.approx(
        llm.cost["total_cost"]
    )
