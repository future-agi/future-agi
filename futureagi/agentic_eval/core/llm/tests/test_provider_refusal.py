"""Tests for sanitizing and surfacing 4xx provider refusals from judge LLM calls."""

from unittest.mock import patch

import httpx
import litellm
import pytest
from botocore.exceptions import EndpointConnectionError, ReadTimeoutError

from agentic_eval.core.llm.completion_result import (
    ProviderRequestRefusalError,
    extract_provider_refusal,
    is_model_unreachable,
    sanitize_provider_refusal_message,
)
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)
from ee.licensing.activation_client import ManagedServiceError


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

    @pytest.mark.parametrize(
        ("said", "shown"),
        [
            (
                "UpstreamError: gpu-7.internal:8000 refused max_tokens",
                "[address] refused max_tokens",
            ),
            (
                "No route to 10.1.2.3:443 or 10.1.2.3",
                "No route to [address] or [address]",
            ),
            ("Cannot reach [fd00::1:2]:8000 now", "Cannot reach [address] now"),
            (
                "litellm.exceptions.BadRequestError: see judge.example.com/v1/x",
                "see [address]",
            ),
            # Names of models and of fields have dots and numbers too.
            *(
                (text, text)
                for text in (
                    "Model us.anthropic.claude-sonnet-4-5-20250929-v1:0 is not found",
                    "gpt-4.1 takes at most 128000 tokens; messages.0.content is 200,001",
                    "temperature must be 0.0 to 2.0, at 10:30",
                )
            ),
        ],
    )
    def test_names_no_address_and_no_class(self, said, shown):
        exc = litellm.BadRequestError(message=said, model="m", llm_provider="openai")
        exc.body = {"error": {"message": said}}

        assert sanitize_provider_refusal_message(exc).endswith(f": {shown}")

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


class TestGetCompletionNonRetryableRefusalsAndFallbackPricing:
    def _make_direct_llm(self, model="anthropic/claude-opus-4-6"):
        llm = _make_llm(api_key="sk-test-secret-1234567890", model=model)
        llm.provider = "anthropic"
        llm.is_judge = False
        llm.last_finish_reason = None
        llm._gateway_client = None
        llm._async_gateway_client = None
        llm._requires_managed_transport = lambda _m=None: False
        llm._prepare_completion_payload = lambda messages, *_a, **_kw: {
            "model": llm.model_name,
            "messages": list(messages),
            "max_tokens": llm.max_tokens,
            "temperature": llm.temperature,
        }
        llm._given_key_arguments = lambda: {"api_key": llm.api_key}
        return llm

    @pytest.mark.parametrize(
        ("make_exc", "expected_status"),
        [
            (
                lambda: litellm.BadRequestError(
                    message="bad schema", model="gpt-5", llm_provider="openai"
                ),
                400,
            ),
            (
                lambda: litellm.AuthenticationError(
                    message="bad api key sk-secret123456",
                    model="gpt-5",
                    llm_provider="openai",
                ),
                401,
            ),
            (
                lambda: litellm.PermissionDeniedError(
                    message="forbidden",
                    model="gpt-5",
                    llm_provider="openai",
                    response=__import__("httpx").Response(
                        403,
                        request=__import__("httpx").Request(
                            "POST", "https://api.openai.com/v1/chat/completions"
                        ),
                    ),
                ),
                403,
            ),
            (
                lambda: litellm.APIError(
                    status_code=413,
                    message="payload too large",
                    model="gpt-5",
                    llm_provider="openai",
                ),
                413,
            ),
            (
                lambda: litellm.UnprocessableEntityError(
                    message="unprocessable",
                    model="gpt-5",
                    llm_provider="openai",
                    response=__import__("httpx").Response(
                        422,
                        request=__import__("httpx").Request(
                            "POST", "https://api.openai.com/v1/chat/completions"
                        ),
                    ),
                ),
                422,
            ),
            (
                lambda: litellm.RateLimitError(
                    message="spend cap exceeded for this org",
                    model="gpt-5",
                    llm_provider="openai",
                ),
                429,
            ),
        ],
    )
    def test_sync_refusal_is_not_retried_and_is_the_error_when_the_fallback_fails(
        self, monkeypatch, make_exc, expected_status
    ):
        llm = self._make_direct_llm()
        calls = []

        def fail_once(**_kw):
            calls.append(1)
            raise make_exc()

        monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", fail_once)
        with (
            patch.object(
                llm,
                "_handle_final_fallback",
                side_effect=ValueError("FAILED_TO_PROCESS_EVALUATION"),
            ) as fallback,
            patch("agentic_eval.core.llm.llm.time.sleep") as sleep,
        ):
            with pytest.raises(ProviderRequestRefusalError) as caught:
                llm._get_completion_content([{"role": "user", "content": "hi"}])

        assert len(calls) == 1
        assert caught.value.status_code == expected_status
        assert "sk-secret123456" not in str(caught.value)
        fallback.assert_called_once()
        sleep.assert_not_called()

    @pytest.mark.parametrize(
        ("model", "error", "message"),
        [
            ("", litellm.BadRequestError, "LLM Provider NOT provided"),
            ("some-model", litellm.AuthenticationError, "invalid platform key"),
            ("some-model", litellm.ContextWindowExceededError, "prompt is too long"),
        ],
    )
    @pytest.mark.parametrize("own_key", [True, False], ids=["own-key", "platform-key"])
    def test_a_refused_model_goes_straight_to_the_fallback_models(
        self, monkeypatch, own_key, model, error, message
    ):
        """The first model has no name on a self-hosted install with only an
        OpenAI key, and litellm answers 400."""
        import asyncio

        llm = self._make_direct_llm(model=model)
        if not own_key:
            llm.api_key = None
            llm._given_key_arguments = lambda: {}
        calls = []

        def refuse(**_kw):
            calls.append(1)
            raise error(message=message, model=model, llm_provider="")

        async def refuse_async(**_kw):
            refuse()

        monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", refuse)
        monkeypatch.setattr(
            "agentic_eval.core.llm.llm.litellm.acompletion", refuse_async
        )
        messages = [{"role": "user", "content": "hi"}]
        with (
            patch.object(llm, "_handle_final_fallback", return_value="ok") as fallback,
            patch.object(
                llm, "_handle_final_fallback_async", return_value="ok"
            ) as fallback_async,
            patch("agentic_eval.core.llm.llm.time.sleep") as sleep,
            patch("agentic_eval.core.llm.llm.asyncio.sleep") as sleep_async,
        ):
            assert llm._get_completion_content(messages) == "ok"
            assert len(calls) == 1
            assert asyncio.run(llm._get_completion_content_async(messages)) == "ok"
            assert len(calls) == 2

        fallback.assert_called_once()
        fallback_async.assert_called_once()
        sleep.assert_not_called()
        sleep_async.assert_not_called()

    @pytest.mark.parametrize(
        ("status_code", "error_type", "code", "final"),
        [
            (403, "guardrail_error", "content_blocked", True),
            (429, "rate_limit_error", "rate_limit_exceeded", False),
        ],
    )
    def test_a_refusal_by_the_gateways_policy_is_final_unless_it_is_temporary(
        self, monkeypatch, status_code, error_type, code, final
    ):
        from agentcc.services.platform_key import is_gateway_policy_refusal

        llm = self._make_direct_llm()
        calls = []

        def refuse(**_kw):
            calls.append(1)
            error = litellm.APIError(
                status_code=status_code,
                message="refused",
                model="gpt-5",
                llm_provider="openai",
            )
            error.body = {"error": {"type": error_type, "code": code}}
            assert is_gateway_policy_refusal(error)
            raise error

        monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", refuse)
        messages = [{"role": "user", "content": "hi"}]
        with (
            patch.object(llm, "_handle_final_fallback", return_value="ok") as fallback,
            patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        ):
            if final:
                with pytest.raises(ProviderRequestRefusalError):
                    llm._get_completion_content(messages)
                assert len(calls) == 1
                fallback.assert_not_called()
            else:
                assert llm._get_completion_content(messages) == "ok"
                assert len(calls) == 3
                fallback.assert_called_once()

    def test_async_refusal_is_not_retried_and_is_the_error_when_the_fallback_fails(
        self, monkeypatch
    ):
        import asyncio

        llm = self._make_direct_llm()
        calls = []

        async def fail_once(**_kw):
            calls.append(1)
            raise litellm.AuthenticationError(
                message="invalid api key", model="gpt-5", llm_provider="openai"
            )

        monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.acompletion", fail_once)
        with patch.object(
            llm,
            "_handle_final_fallback_async",
            side_effect=ValueError("FAILED_TO_PROCESS_EVALUATION"),
        ) as fallback:
            with pytest.raises(ProviderRequestRefusalError) as caught:
                asyncio.run(
                    llm._get_completion_content_async(
                        [{"role": "user", "content": "hi"}]
                    )
                )

        assert len(calls) == 1
        assert caught.value.status_code == 401
        fallback.assert_called_once()

    @pytest.mark.parametrize(
        ("model", "error", "message"),
        [
            ("", litellm.BadRequestError, "LLM Provider NOT provided"),
            ("some-model", litellm.AuthenticationError, "invalid platform key"),
            ("some-model", litellm.ContextWindowExceededError, "prompt is too long"),
        ],
    )
    def test_a_refused_platform_model_goes_straight_to_the_fallback_models(
        self, monkeypatch, model, error, message
    ):
        """With no key of the caller's own, as 'Write with AI' runs: on a
        self-hosted install with only an OpenAI key the platform's first model
        has no name, and litellm answers 400."""
        import asyncio

        llm = self._make_direct_llm(model=model)
        llm.api_key = None
        llm._given_key_arguments = lambda: {}
        calls = []

        def refuse(**_kw):
            calls.append(1)
            raise error(message=message, model=model, llm_provider="")

        async def refuse_async(**_kw):
            refuse()

        monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", refuse)
        monkeypatch.setattr(
            "agentic_eval.core.llm.llm.litellm.acompletion", refuse_async
        )
        messages = [{"role": "user", "content": "hi"}]
        with (
            patch.object(llm, "_handle_final_fallback", return_value="ok") as fallback,
            patch.object(
                llm, "_handle_final_fallback_async", return_value="ok"
            ) as fallback_async,
            patch("agentic_eval.core.llm.llm.time.sleep") as sleep,
            patch("agentic_eval.core.llm.llm.asyncio.sleep") as sleep_async,
        ):
            assert llm._get_completion_content(messages) == "ok"
            assert len(calls) == 1
            assert asyncio.run(llm._get_completion_content_async(messages)) == "ok"
            assert len(calls) == 2

        fallback.assert_called_once()
        fallback_async.assert_called_once()
        sleep.assert_not_called()
        sleep_async.assert_not_called()

    def test_transient_503_retries_and_falls_back_with_fallback_model_pricing(
        self, monkeypatch
    ):
        from types import SimpleNamespace

        from agentic_eval.core.utils.model_config import ModelConfigs

        llm = self._make_direct_llm(model="custom/primary-model")
        primary_calls = []

        def fake_completion(**kwargs):
            if kwargs["model"] == "custom/primary-model":
                primary_calls.append(1)
                raise litellm.ServiceUnavailableError(
                    message="overloaded",
                    model="custom/primary-model",
                    llm_provider="openai",
                )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
                usage=SimpleNamespace(
                    prompt_tokens=100, completion_tokens=50, total_tokens=150
                ),
            )

        priced_models = []

        def fake_calc_cost(model_name, _usage, **_options):
            priced_models.append(model_name)
            return {
                "prompt_cost": 0.001,
                "completion_cost": 0.002,
                "total_cost": 0.003,
                "pricing_source": "available_models",
            }

        monkeypatch.setattr(
            "agentic_eval.core.llm.llm.litellm.completion", fake_completion
        )
        monkeypatch.setattr(
            "agentic_eval.core.llm.llm.calculate_total_cost", fake_calc_cost
        )
        with (
            patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
            patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        ):
            out = llm._get_completion_content([{"role": "user", "content": "hi"}])

        assert out == "ok"
        assert len(primary_calls) == 3
        assert priced_models == [ModelConfigs.VERTEX_GEMINI_3_7_FLASH.model_name]


def _with_status(status_code, **body):
    request = httpx.Request("POST", "http://gateway.invalid/v1/chat/completions")
    response = httpx.Response(status_code, request=request, **body)
    return httpx.HTTPStatusError("failed", request=request, response=response)


@pytest.mark.parametrize(
    "model",
    [
        "openai/judge-x",
        "falcon_ai",
        "operator@example.invalid",
        "inference.INTERNAL/judge",
        "http://10.0.0.1:8000/judge",
        "arn:aws:bedrock:us-east-1:123456789012:profile/judge",
        "sk-live-secret9876543210",
    ],
)
def test_a_model_that_the_gateway_lacks_is_told_without_its_name(model):
    """A name can hold an address, an account or a key."""
    message = (
        f'model "{model}" not found in any configured provider. '
        "Configure model_map or use 'provider/model' format."
    )
    error = _with_status(404, json={"error": {"message": message}})

    status_code, reason = extract_provider_refusal(error)

    assert status_code == 404
    assert reason == (
        "The AI gateway does not have this model. Trying again will not help until it "
        "is set up there."
    )


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ConnectError("refused"), True),
        (httpx.ReadTimeout("slow"), True),
        (TimeoutError("the run took too long"), True),
        # LiteLLM gives a lost connection the status 500.
        (litellm.APIConnectionError("x", llm_provider="openai", model="m"), True),
        (litellm.Timeout("x", llm_provider="openai", model="m"), True),
        (EndpointConnectionError(endpoint_url="https://bedrock.invalid"), True),
        (ReadTimeoutError(endpoint_url="https://bedrock.invalid"), True),
        (_with_status(408), True),
        (_with_status(502), True),
        (_with_status(503), True),
        (_with_status(504), True),
        (_with_status(500), False),
        (_with_status(404), False),
        (_with_status(429), False),
        (ValueError("bad answer"), False),
        (ManagedServiceError("ACTIVATION_FAILED", "x", temporary=True), True),
        (ManagedServiceError("ACTIVATION_FAILED", "x"), False),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else None,
)
def test_is_model_unreachable(error, expected):
    assert is_model_unreachable(error) is expected
    wrapped = ValueError("LLM call failed")
    wrapped.__cause__ = error
    assert is_model_unreachable(wrapped) is expected


@pytest.mark.parametrize("model", ["gpt-5", "turing_large"])
@pytest.mark.parametrize("answered", [False, True], ids=["no-answer", "bad-answer"])
def test_an_llm_evaluation_says_that_its_model_did_not_answer(
    monkeypatch, model, answered
):
    """The address of the model is not told. Any other failure stays as it was."""
    from agentic_eval.core_evals.fi_utils.exceptions import (
        EVAL_MODEL_NOT_ANSWERING,
        UpstreamUnavailableError,
    )

    # A Turing judge fetches its gateway client when it is made.
    monkeypatch.setattr(LLM, "_init_client", lambda *_args, **_kwargs: None)
    evaluator = CustomPromptEvaluator(
        rule_prompt="Grade {{input}}", model=model, api_key="sk-secret-value-1234"
    )
    if answered:
        failure: Exception = RuntimeError("no verdict in the answer")
    elif model == "gpt-5":
        failure = httpx.ConnectError("http://10.0.0.1:8000 refused")
    else:
        from ee.licensing.activation_client import ManagedServiceError

        failure = ManagedServiceError("GATEWAY_UNREACHABLE", "http://10.0.0.1:8000")

    def fail(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(evaluator, "call_llm", fail)
    monkeypatch.setattr("ee.turing.client.TuringClient.chat_completion", fail)
    with pytest.raises(ValueError) as raised:
        evaluator._evaluate(required_keys=["input"], input="hello")

    assert isinstance(raised.value, UpstreamUnavailableError) is not answered
    if not answered:
        assert raised.value.told == EVAL_MODEL_NOT_ANSWERING
        assert "10.0.0.1" not in str(raised.value)


def test_a_managed_model_at_its_limit_says_so(monkeypatch):
    from agentic_eval.core_evals.fi_utils.exceptions import (
        EVAL_MODEL_AT_ITS_LIMIT,
        UpstreamUnavailableError,
    )

    monkeypatch.setattr(LLM, "_init_client", lambda *_args, **_kwargs: None)
    evaluator = CustomPromptEvaluator(
        rule_prompt="Grade {{input}}", model="turing_large", api_key="x"
    )

    def fail(*_args, **_kwargs):
        raise ManagedServiceError("RATE_LIMITED", "HTTP 429 from http://10.0.0.1:8000")

    monkeypatch.setattr(evaluator, "call_llm", fail)
    monkeypatch.setattr("ee.turing.client.TuringClient.chat_completion", fail)
    with pytest.raises(UpstreamUnavailableError) as raised:
        evaluator._evaluate(required_keys=["input"], input="hello")

    assert raised.value.told == EVAL_MODEL_AT_ITS_LIMIT
    assert "10.0.0.1" not in str(raised.value)
