"""Provider dispatch, not evaluator.run entry, makes an unknown charge possible."""

from unittest.mock import Mock

import pytest

from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)


def custom(monkeypatch, **config):
    # Exercise call_llm's real routing and validation, not client setup.
    monkeypatch.setattr(LLM, "_init_client", lambda *args: None)
    monkeypatch.setattr(LLM, "_requires_managed_transport", lambda *args: False)
    return CustomPromptEvaluator(rule_prompt="Judge the response", **config)


def test_custom_key_refusal_inside_run_is_not_a_dispatch(monkeypatch):
    evaluator = custom(
        monkeypatch, model="vertex_ai/test", provider="vertex_ai", api_key="test"
    )
    create = Mock(side_effect=AssertionError("must refuse before dispatch"))
    monkeypatch.setattr("litellm.completion", create)
    with pytest.raises(ValueError):
        evaluator.run()
    create.assert_not_called()
    assert evaluator.paid_call_started is False


def test_custom_dispatch_failure_and_later_preflight_are_independent(monkeypatch):
    evaluator = custom(monkeypatch, model="gpt-4o", provider="openai", api_key="test")
    states = []

    def create(**kwargs):
        states.append(evaluator.paid_call_started)
        raise TimeoutError("no completion received")

    monkeypatch.setattr("litellm.completion", create)
    with pytest.raises(ValueError, match="no completion received"):
        evaluator.run()
    assert states == [True]
    assert evaluator.paid_call_started is True

    with pytest.raises(ValueError, match="Missing required key"):
        evaluator.run(required_keys=["absent"])
    assert evaluator.paid_call_started is False


@pytest.mark.requires_ee
def test_jev_client_key_refusal_inside_run_is_not_a_dispatch(monkeypatch):
    from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator
    from ee.jev.client import JevGatewayError

    evaluator = JevEvaluator(rule_prompt="Judge", model="jev-latest")
    post = Mock(side_effect=AssertionError("must refuse before dispatch"))
    monkeypatch.setattr("httpx.post", post)
    with pytest.raises(JevGatewayError, match="JEV_KEY_MISSING"):
        evaluator.run()
    post.assert_not_called()
    assert evaluator.paid_call_started is False


@pytest.mark.requires_ee
@pytest.mark.parametrize("native", [True, False], ids=["jev", "decision"])
def test_typed_response_failure_after_dispatch_counts(monkeypatch, settings, native):
    import httpx

    from ee.decisions.errors import DecisionResponseError
    from ee.decisions.evaluator import DecisionEvaluator
    from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator
    from ee.jev.validation import JevResponseError

    settings.JEV_TRANSPORT = "direct"
    cls, model, error = (
        (JevEvaluator, "jev-latest", JevResponseError)
        if native
        else (
            DecisionEvaluator,
            "decision/openrouter/morph/reflex",
            DecisionResponseError,
        )
    )
    evaluator = cls(rule_prompt="Judge", model=model, api_key="test")
    monkeypatch.setattr(
        evaluator.client, "_gateway_url", lambda: "https://unused.invalid/v1/systemone"
    )
    states = []

    def post(*args, **kwargs):
        states.append(evaluator.paid_call_started)
        return httpx.Response(200, json={})  # Got a response, but cannot score it.

    monkeypatch.setattr(httpx, "post", post)
    with pytest.raises(error):
        evaluator.run()
    assert states == [True]
    assert evaluator.paid_call_started is True
