"""A failed execution-model call is not graded as if it were model output.

Reasoning models reject a fixed temperature or seed. The direct evaluator used
to turn that failure into the string "Error: ..." and score it, so an
optimisation ranked prompts on error text with nothing shown to the user.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit


class _UnsupportedParams(Exception):
    pass


def _reply(text):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))]
    )


def _evaluator(monkeypatch, fake_acompletion):
    import litellm

    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    evaluator = DirectEvaluator(
        user_eval_configs=[SimpleNamespace(name="Relevance")],
        execution_model="reasoning-model",
    )
    graded = MagicMock(return_value=(1.0, "graded"))
    monkeypatch.setattr(evaluator, "_run_eval_with_config", graded)
    return evaluator, graded


def _rows():
    return [{"agent_prompt": "Answer {{q}}", "input": {"q": "hi"}}]


def test_unsupported_sampling_params_are_dropped(monkeypatch):
    sent = {}

    async def reasoning_model(**kwargs):
        sent.update(kwargs)
        if not kwargs.get("drop_params") and kwargs.get("temperature") != 1:
            raise _UnsupportedParams("temperature must be 1")
        return _reply("a real answer")

    evaluator, graded = _evaluator(monkeypatch, reasoning_model)

    results = evaluator.evaluate(_rows())

    assert sent["drop_params"] is True
    assert results[0].measured is True
    assert results[0].metadata["output"] == "a real answer"
    assert graded.call_count == 1


def test_failed_model_call_is_not_measured_and_never_graded(monkeypatch):
    async def always_fails(**kwargs):
        raise _UnsupportedParams("temperature must be 1")

    evaluator, graded = _evaluator(monkeypatch, always_fails)

    results = evaluator.evaluate(_rows())

    assert results[0].measured is False
    assert "model call failed" in results[0].reason
    assert "Relevance" in results[0].reason
    graded.assert_not_called()
    assert "output" not in results[0].metadata
    assert results[0].metadata["not_measured"][0]["eval"] == "Relevance"
    assert results[0].metadata["not_measured_code"] == "model_call_failed"


def test_a_denial_from_the_model_call_is_raised_not_graded(monkeypatch):
    from tfc.utils.evaluation_denials import EvaluationDenied

    async def denied(**kwargs):
        raise EvaluationDenied("Synthetic budget paused.", code="BUDGET_PAUSED")

    evaluator, graded = _evaluator(monkeypatch, denied)

    with pytest.raises(EvaluationDenied) as stopped:
        evaluator.evaluate(_rows())

    assert stopped.value.code == "BUDGET_PAUSED"
    graded.assert_not_called()


def test_call_failure_raises_instead_of_returning_error_text(monkeypatch):
    import asyncio

    from ee.agenthub.fix_your_agent.direct_evaluator import ExecutionModelCallFailed

    async def always_fails(**kwargs):
        raise _UnsupportedParams("temperature must be 1")

    evaluator, _ = _evaluator(monkeypatch, always_fails)

    with pytest.raises(ExecutionModelCallFailed) as failed:
        asyncio.run(evaluator._call_llm_async("hello"))

    assert isinstance(failed.value.__cause__, _UnsupportedParams)
