"""Unit tests for LLM._update_cost behavior on unknown models."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agentic_eval.core.llm.llm import LLM


def _make_stub_llm(model_name: str, initial_total_cost=0):
    inst = object.__new__(LLM)
    inst.model_name = model_name
    inst.token_usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 500,
        "total_tokens": 1500,
    }
    inst.cost = {
        "total_cost": initial_total_cost,
        "prompt_cost": 0,
        "completion_cost": 0,
    }
    return inst


@pytest.mark.unit
def test_llm_update_cost_unknown_model_without_response_cost_sets_none():
    llm = _make_stub_llm("unknown-vendor/custom-unlisted-model-999")
    llm._update_cost(response=SimpleNamespace(_hidden_params={}))
    assert llm.cost["total_cost"] is None
    assert llm.cost["prompt_cost"] is None
    assert llm.cost["completion_cost"] is None
    assert llm.cost["pricing_source"] == "unknown"


@pytest.mark.unit
def test_llm_update_cost_unknown_model_uses_response_cost_even_after_none():
    llm = _make_stub_llm(
        "unknown-vendor/custom-unlisted-model-999", initial_total_cost=None
    )
    llm._update_cost(response=SimpleNamespace(_hidden_params={"response_cost": 0.0125}))
    assert llm.cost["total_cost"] == pytest.approx(0.0125)
    assert llm.cost["pricing_source"] == "response"
