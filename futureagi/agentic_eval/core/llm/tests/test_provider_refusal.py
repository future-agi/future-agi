"""Tests for sanitizing and surfacing 4xx provider refusals from judge LLM calls."""

from unittest.mock import patch

import litellm
import pytest

from agentic_eval.core.llm.completion_result import (
    ProviderRequestRefusalError,
    sanitize_provider_refusal_message,
)
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)


def _make_llm(api_key="sk-test-secret-1234567890", model="gpt-5"):
    with patch.object(LLM, "_init_client", lambda self, **kw: None):
        llm = LLM.__new__(LLM)
        llm.provider = "openai"
        llm.model_name = model
        llm.temperature = 0.0
        llm.max_tokens = 256
        llm.api_key = api_key
        llm.token_usage = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        llm.cost = {"prompt_cost": 0.0, "completion_cost": 0.0, "total_cost": 0.0}
        return llm


class TestSanitizeProviderRefusalMessage:
    def test_redacts_secrets_and_formats_structured_openai_error(self):
        exc = litellm.BadRequestError(
            message=(
                "litellm.BadRequestError: OpenAIException - Invalid schema for "
                "response_format 'eval_result': In context=(), 'additionalProperties' "
                "is required to be supplied and to be false. "
                "Authorization: Bearer sk-live-secret9876543210 "
                "https://user:supersecret@api.example.com/v1/responses"
            ),
            model="gpt-5",
            llm_provider="openai",
        )
        exc.body = {
            "error": {
                "message": (
                    "Invalid schema for response_format 'eval_result': "
                    "In context=(), 'additionalProperties' is required to be supplied and to be false. "
                    "api_key=sk-secretkey999999"
                )
            }
        }
        msg = sanitize_provider_refusal_message(exc)
        assert "HTTP 400" in msg
        assert "additionalProperties" in msg
        assert "sk-secretkey999999" not in msg
        assert "sk-live-secret9876543210" not in msg
        assert "supersecret" not in msg
        assert "[REDACTED]" in msg

    def test_truncates_overlong_provider_message(self):
        exc = litellm.AuthenticationError(
            message="Invalid key " + ("x" * 400),
            model="gpt-5",
            llm_provider="openai",
        )
        msg = sanitize_provider_refusal_message(exc, max_len=120)
        assert len(msg) == 120
        assert msg.endswith("...")
        assert "HTTP 401" in msg


class TestCallLlmProviderRefusal:
    def test_call_llm_raises_provider_request_refusal_on_litellm_400(self, monkeypatch):
        llm = _make_llm()
        exc = litellm.BadRequestError(
            message="litellm.BadRequestError: Invalid schema: additionalProperties required; api_key=sk-abc123456789",
            model="gpt-5",
            llm_provider="openai",
        )
        monkeypatch.setattr(
            "agentic_eval.core.llm.llm.litellm.completion",
            lambda **_kw: (_ for _ in ()).throw(exc),
        )
        with pytest.raises(ProviderRequestRefusalError) as caught:
            llm.call_llm([{"role": "user", "content": "hi"}], provider="openai")

        assert caught.value.status_code == 400
        assert "additionalProperties" in str(caught.value)
        assert "sk-abc123456789" not in str(caught.value)

    def test_custom_prompt_evaluator_preserves_provider_refusal(self, monkeypatch):
        evaluator = CustomPromptEvaluator(
            rule_prompt="Grade {{input}}",
            model="gpt-5",
            api_key="sk-secret-value-1234",
        )
        refusal = ProviderRequestRefusalError(
            "Provider rejected request (HTTP 401): Incorrect API key provided.",
            status_code=401,
        )
        monkeypatch.setattr(
            evaluator, "call_llm", lambda **_kw: (_ for _ in ()).throw(refusal)
        )
        with pytest.raises(ProviderRequestRefusalError) as caught:
            evaluator._evaluate(required_keys=["input"], input="hello")

        assert caught.value is refusal
