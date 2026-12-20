"""Unit tests for GEPAOptimizer reflection LM key plumbing."""

import re
import socket

import litellm
import pytest

from ee.agent_opt.optimizers.gepa import GEPAOptimizer
from model_hub.utils.custom_model_credentials import (
    MODEL_PROVIDER_MISMATCH,
    PROVIDER_UNKNOWN,
)


class FakeResponse:
    def __init__(self, content):
        message = type("M", (), {"content": content})()
        self.choices = [type("C", (), {"message": message})()]


@pytest.fixture(autouse=True)
def _stub_synthetic_endpoint_dns(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "llm.example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fake_getaddrinfo)


@pytest.fixture
def optimizer():
    optimizer = GEPAOptimizer(reflection_model="gemini/gemini-2.5-flash")
    # Credentials always come with the provider they were saved for.
    optimizer.api_key_provider = "gemini"
    return optimizer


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


def test_string_key_is_pinned_to_its_provider(optimizer, monkeypatch):
    calls = []

    def fake_completion(**kwargs):
        calls.append(kwargs)
        return FakeResponse("ok")

    monkeypatch.setattr(litellm, "completion", fake_completion)
    optimizer.api_key = "sk-org-key"

    lm = optimizer._build_reflection_lm()
    lm("prompt")
    assert len(calls) == 2  # auth pre-flight + reflection call
    for call in calls:
        assert call["model"] == "gemini/gemini-2.5-flash"
        assert call["api_key"] == "sk-org-key"
        assert call["custom_llm_provider"] == "gemini"
        assert "api_base" not in call


def test_string_key_without_provider_raises_before_any_call(optimizer, monkeypatch):
    calls = []
    monkeypatch.setattr(litellm, "completion", lambda **kw: calls.append(kw))
    optimizer.api_key = "sk-org-key"
    optimizer.api_key_provider = None

    with pytest.raises(ValueError, match=re.escape(PROVIDER_UNKNOWN)):
        optimizer._build_reflection_lm()
    assert calls == []


def test_reflection_model_for_another_provider_raises_before_any_call(monkeypatch):
    calls = []
    monkeypatch.setattr(litellm, "completion", lambda **kw: calls.append(kw))
    optimizer = GEPAOptimizer(reflection_model="vertex_ai/gemini-2.5-pro")
    optimizer.api_key = "sk-org-key"
    optimizer.api_key_provider = "anthropic"

    with pytest.raises(ValueError, match=re.escape(MODEL_PROVIDER_MISMATCH)):
        optimizer._build_reflection_lm()
    assert calls == []


def test_dict_credential_is_unpacked_for_reflection(monkeypatch):
    calls = []

    def fake_completion(**kwargs):
        calls.append(kwargs)
        return FakeResponse("improved")

    monkeypatch.setattr(litellm, "completion", fake_completion)
    optimizer = GEPAOptimizer(reflection_model="my-hosted-model")
    optimizer.api_key = {
        "api_key": "sk-synthetic-not-a-real-key",
        "api_base": "https://llm.example.test/v1",
    }
    optimizer.api_key_provider = "openai"

    lm = optimizer._build_reflection_lm()
    assert lm("rewrite this prompt") == "improved"

    assert len(calls) == 2  # auth pre-flight + reflection call
    for call in calls:
        assert isinstance(call["api_key"], str)
        assert call["api_key"] == "sk-synthetic-not-a-real-key"
        assert call["api_base"] == "https://llm.example.test/v1"
        assert call["model"] == "openai/my-hosted-model"
        assert not any(isinstance(value, dict) for value in call.values())


def test_optimize_forwards_provider_from_kwargs(monkeypatch):
    from ee.agent_opt.optimizers import gepa as gepa_module

    calls = []

    def fake_completion(**kwargs):
        calls.append(kwargs)
        return FakeResponse("ok")

    class FakeGepaResult:
        best_candidate = "seed prompt"
        val_aggregate_scores = [0.5]
        best_idx = 0

    monkeypatch.setattr(litellm, "completion", fake_completion)
    monkeypatch.setattr(
        gepa_module, "optimize_anything", lambda **_kwargs: FakeGepaResult()
    )
    optimizer = GEPAOptimizer(reflection_model="my-hosted-model")

    optimizer.optimize(
        evaluator=None,
        data_mapper=None,
        dataset=[{"id": "row-1"}],
        initial_prompts=["seed prompt"],
        api_key={
            "api_key": "sk-synthetic-not-a-real-key",
            "api_base": "https://llm.example.test/v1",
        },
        api_key_provider="openai",
    )

    assert optimizer.api_key_provider == "openai"
    assert calls, "auth pre-flight did not run"
    assert calls[0]["api_key"] == "sk-synthetic-not-a-real-key"
    assert calls[0]["model"] == "openai/my-hosted-model"


def test_dict_credential_without_provider_raises_before_any_call(
    optimizer, monkeypatch
):
    calls = []
    monkeypatch.setattr(litellm, "completion", lambda **kw: calls.append(kw))
    optimizer.api_key = {
        "api_key": "sk-synthetic-not-a-real-key",
        "api_base": "https://llm.example.test/v1",
    }
    optimizer.api_key_provider = None

    with pytest.raises(ValueError, match=re.escape(PROVIDER_UNKNOWN)):
        optimizer._build_reflection_lm()
    assert calls == []
