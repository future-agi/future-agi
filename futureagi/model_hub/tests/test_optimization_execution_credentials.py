"""Regression tests for workspace execution credentials in dataset optimization."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator


def test_direct_evaluator_uses_workspace_credential_with_or_without_ambient_env(
    monkeypatch,
):
    captured_calls = []

    async def fake_acompletion(**kwargs):
        captured_calls.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="answer"))]
        )

    evaluator = DirectEvaluator(
        user_eval_configs=[],
        execution_model="gpt-4o",
        initial_agent_prompt="Answer: {{question}}",
        api_key="sk-workspace-key-123",
        api_key_provider="openai",
    )

    # 1. Worker has NO ambient OPENAI_API_KEY
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with patch("litellm.acompletion", side_effect=fake_acompletion):
        out1 = asyncio.run(evaluator._call_llm_async("Answer: hi"))
    assert out1 == "answer"
    assert captured_calls[-1]["api_key"] == "sk-workspace-key-123"

    # 2. Worker HAS a different ambient OPENAI_API_KEY — workspace key must still win
    monkeypatch.setenv("OPENAI_API_KEY", "sk-worker-ambient-999")
    with patch("litellm.acompletion", side_effect=fake_acompletion):
        out2 = asyncio.run(evaluator._call_llm_async("Answer: hi again"))
    assert out2 == "answer"
    assert captured_calls[-1]["api_key"] == "sk-workspace-key-123"


def test_direct_evaluator_auth_failure_is_not_graded_by_judge():
    judge_mock = MagicMock(return_value=(1.0, "should not be called"))

    async def fake_auth_fail(**kwargs):
        raise RuntimeError("AuthenticationError: invalid api key sk-secret")

    evaluator = DirectEvaluator(
        user_eval_configs=[SimpleNamespace(name="accuracy")],
        execution_model="gpt-4o",
        initial_agent_prompt="Answer: {{question}}",
        api_key="sk-bad-workspace-key",
        api_key_provider="openai",
    )

    with (
        patch("litellm.acompletion", side_effect=fake_auth_fail),
        patch.object(evaluator, "_run_eval_with_config", judge_mock),
    ):
        results = evaluator.evaluate(
            [
                {
                    "agent_prompt": "Answer: {{question}}",
                    "input": {"question": "2+2?"},
                }
            ]
        )

    assert len(results) == 1
    judge_mock.assert_not_called()
    assert results[0].measured is False
    assert results[0].metadata.get("not_measured_code") == "model_call_failed"
    assert "sk-secret" not in (results[0].reason or "")


def test_fix_your_agent_passes_separate_execution_credential_to_direct_evaluator():
    pytest.importorskip("optuna")
    pytest.importorskip("gepa")
    from ee.agenthub.fix_your_agent.fix_your_agent import FixYourAgent

    org = SimpleNamespace(id="org-1")
    ws = SimpleNamespace(id="ws-1")
    constructed = {}

    class StubDirectEvaluator:
        def __init__(self, **kwargs):
            constructed.update(kwargs)

        def evaluate(self, inputs):
            return []

    def fake_get_creds(model_name, organization_id, workspace_id=None):
        if model_name == "claude-3-5-sonnet":
            return "sk-exec-workspace-key", "anthropic"
        return "sk-opt-workspace-key", "openai"

    agent = FixYourAgent()
    with (
        patch(
            "ee.agenthub.fix_your_agent.direct_evaluator.DirectEvaluator",
            StubDirectEvaluator,
        ),
        patch(
            "simulate.utils.llm.get_credentials_for_model",
            side_effect=fake_get_creds,
        ),
        patch("ee.agenthub.fix_your_agent.fix_your_agent.check_optimizer_credentials"),
        patch(
            "ee.agenthub.fix_your_agent.fix_your_agent.RandomSearchOptimizer",
            side_effect=RuntimeError("stop-after-evaluator-init"),
        ),
    ):
        with pytest.raises(RuntimeError, match="stop-after-evaluator-init"):
            agent.optimize(
                initial_agent_prompt="Answer: {{q}}",
                scenarios=[{"input": {"q": "hello"}}],
                eval_configs=[],
                optimizer_type="random_search",
                optimization_model="gpt-4o",
                api_key="sk-opt-workspace-key",
                api_key_provider="openai",
                organization=org,
                workspace=ws,
                use_direct_evaluation=True,
                execution_model="claude-3-5-sonnet",
            )

    assert constructed["execution_model"] == "claude-3-5-sonnet"
    assert constructed["api_key"] == "sk-exec-workspace-key"
    assert constructed["api_key_provider"] == "anthropic"
