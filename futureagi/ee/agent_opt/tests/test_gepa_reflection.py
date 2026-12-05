"""Unit tests for GEPAOptimizer reflection LM key plumbing."""

from functools import partial

import litellm
import pytest

from ee.agent_opt.datamappers import BasicDataMapper
from ee.agent_opt.optimizers import gepa as gepa_optimizer
from ee.agent_opt.optimizers.gepa import GEPAOptimizer
from ee.agent_opt.types import SCORING_FAILED, EvaluationResult


class FakeResponse:
    def __init__(self, content):
        message = type("M", (), {"content": content})()
        self.choices = [type("C", (), {"message": message})()]


@pytest.fixture
def optimizer():
    return GEPAOptimizer(reflection_model="gemini/gemini-2.5-flash")


def test_no_key_raises(optimizer):
    with pytest.raises(ValueError, match="No API key provided"):
        optimizer._build_reflection_lm()
    optimizer.api_key = ""
    with pytest.raises(ValueError, match="No API key provided"):
        optimizer._build_reflection_lm()


def test_key_returns_callable_and_forwards_key(optimizer, monkeypatch):
    calls = []

    def fake_completion(**kwargs):
        calls.append(kwargs)
        return FakeResponse("improved")

    monkeypatch.setattr(litellm, "completion", fake_completion)
    optimizer.api_key = "sk-org-key"

    lm = optimizer._build_reflection_lm()
    assert callable(lm)
    assert len(calls) == 1  # auth pre-flight

    result = lm("rewrite this prompt")
    assert result == "improved"
    assert calls[-1]["api_key"] == "sk-org-key"
    assert calls[-1]["drop_params"] is True
    assert calls[-1]["messages"] == [{"role": "user", "content": "rewrite this prompt"}]


def test_callable_passes_message_list_through(optimizer, monkeypatch):
    calls = []

    def fake_completion(**kwargs):
        calls.append(kwargs)
        return FakeResponse("ok")

    monkeypatch.setattr(litellm, "completion", fake_completion)
    optimizer.api_key = "sk-org-key"

    lm = optimizer._build_reflection_lm()
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    lm(messages)
    assert calls[-1]["messages"] is messages


def test_none_content_returns_empty_string(optimizer, monkeypatch):
    monkeypatch.setattr(litellm, "completion", lambda **_: FakeResponse(None))
    optimizer.api_key = "sk-org-key"

    lm = optimizer._build_reflection_lm()
    assert lm("prompt") == ""


def test_rejected_key_fails_fast(optimizer, monkeypatch):
    def rejecting_completion(**_kwargs):
        raise litellm.AuthenticationError(
            message="API key not valid",
            llm_provider="gemini",
            model="gemini/gemini-2.5-flash",
        )

    monkeypatch.setattr(litellm, "completion", rejecting_completion)
    optimizer.api_key = "sk-bad-key"

    with pytest.raises(RuntimeError, match="rejected the configured API key"):
        optimizer._build_reflection_lm()


def test_transient_preflight_error_does_not_block(optimizer, monkeypatch):
    calls = []

    def flaky_completion(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise litellm.RateLimitError(
                message="slow down",
                llm_provider="gemini",
                model="gemini/gemini-2.5-flash",
            )
        return FakeResponse("ok")

    monkeypatch.setattr(litellm, "completion", flaky_completion)
    optimizer.api_key = "sk-org-key"

    lm = optimizer._build_reflection_lm()
    assert lm("prompt") == "ok"


class UnscoredEvaluator:
    def evaluate(self, inputs):
        return [
            EvaluationResult(
                score=0.0, reason="judge unavailable", metadata={SCORING_FAILED: True}
            )
            for _ in inputs
        ]


def test_unscored_input_ends_the_run_instead_of_ranking_it(optimizer, monkeypatch):
    monkeypatch.setattr(litellm, "completion", lambda **_: FakeResponse("Improved."))
    monkeypatch.setattr(
        gepa_optimizer,
        "EngineConfig",
        partial(gepa_optimizer.EngineConfig, parallel=False),
    )
    trials = []

    with pytest.raises(RuntimeError, match="unscored input"):
        optimizer.optimize(
            evaluator=UnscoredEvaluator(),
            data_mapper=BasicDataMapper(
                {"agent_prompt": "generated_output", "question": "question"}
            ),
            dataset=[{"call_execution_id": "row-1", "question": "Question?"}],
            initial_prompts=["You are a support agent."],
            max_metric_calls=4,
            on_trial_callback=lambda **trial: trials.append(trial),
            api_key="synthetic-not-a-real-key",
        )

    assert trials == []
