"""A binding's judge model params (``run_config.model_params``) reach the judge
model call: the engine keeps the key, the LLM-as-a-judge evaluator applies the
valid values, and each completion route sends them. Built-in judges ignore it."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
    judge_model_params,
)
from evaluations.engine.instance import _RUNTIME_ALLOWED_KEYS, create_eval_instance
from model_hub.models.evals_metric import EvalTemplate

JUDGE_CONFIG = {
    "eval_type_id": "CustomPromptEvaluator",
    "output": "Pass/Fail",
    "required_keys": ["input"],
    "rule_prompt": "Is {{input}} polite?",
    "model": "gpt-4o-mini",
}

PROMPT = [{"role": "user", "content": "Is this polite?"}]


def _response(text='{"result": "Pass", "explanation": "ok"}'):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))]
    )


@contextmanager
def _no_client_kwargs(*_args, **_kwargs):
    yield {}


@contextmanager
def _quiet_accounting(evaluator):
    with (
        patch.object(evaluator, "_validate_judge_choice"),
        patch.object(evaluator, "_record_call"),
        patch.object(evaluator, "_requires_managed_transport", return_value=False),
    ):
        yield


def _evaluator(model="gpt-4o-mini", api_key="sk-test-not-real", **kwargs):
    with patch.object(LLM, "_init_client"):
        return CustomPromptEvaluator(
            rule_prompt="Is {{input}} polite?",
            model=model,
            api_key=api_key,
            provider="openai",
            **kwargs,
        )


def _litellm_call(evaluator):
    with (
        _quiet_accounting(evaluator),
        patch("agentic_eval.core.llm.llm.check_litellm_payload_credentials"),
        patch(
            "agentic_eval.core.llm.llm.guarded_litellm_client",
            side_effect=_no_client_kwargs,
        ),
        patch(
            "agentic_eval.core.llm.llm.litellm.completion",
            return_value=_response(),
        ) as completion,
    ):
        evaluator.call_llm(prompt=PROMPT, provider="openai")
    completion.assert_called_once()
    return completion.call_args.kwargs


def _gateway_call(evaluator):
    gateway = MagicMock()
    gateway.chat.completions.create.return_value = _response()
    with (
        _quiet_accounting(evaluator),
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=gateway,
        ),
    ):
        evaluator.call_llm(prompt=PROMPT, provider="openai")
    gateway.chat.completions.create.assert_called_once()
    return gateway.chat.completions.create.call_args.kwargs


class TestJudgeModelParamsValidation:
    def test_keeps_zero_temperature_and_integer_max_tokens(self):
        assert judge_model_params({"temperature": 0, "max_tokens": 256}) == {
            "temperature": 0.0,
            "max_tokens": 256,
        }

    def test_ignores_unknown_keys_and_bad_values(self):
        assert (
            judge_model_params(
                {
                    "top_p": 0.5,
                    "temperature": True,
                    "max_tokens": "256",
                }
            )
            == {}
        )
        assert judge_model_params({"temperature": 3.5, "max_tokens": 0}) == {}
        assert judge_model_params({"temperature": float("nan")}) == {}
        assert judge_model_params({"max_tokens": 12.5}) == {}
        assert judge_model_params({"max_tokens": 128.0}) == {"max_tokens": 128}

    @pytest.mark.parametrize("raw", [None, {}, [], "temperature=0"])
    def test_empty_or_malformed_override_means_no_override(self, raw):
        assert judge_model_params(raw) == {}


def test_model_params_is_a_judge_runtime_override():
    assert "model_params" in _RUNTIME_ALLOWED_KEYS["CustomPromptEvaluator"]


class TestEvaluatorSendsParams:
    def test_gateway_call_sends_zero_temperature_and_max_tokens(self):
        evaluator = _evaluator(
            api_key=None, model_params={"temperature": 0, "max_tokens": 256}
        )
        kwargs = _gateway_call(evaluator)
        assert kwargs["temperature"] == 0
        assert kwargs["max_tokens"] == 256

    def test_provider_key_call_sends_the_chosen_max_tokens(self):
        evaluator = _evaluator(model_params={"temperature": 0, "max_tokens": 256})
        kwargs = _litellm_call(evaluator)
        assert kwargs["temperature"] == 0
        assert kwargs["max_tokens"] == 256

    def test_provider_key_call_without_override_leaves_max_tokens_to_provider(
        self,
    ):
        evaluator = _evaluator()
        kwargs = _litellm_call(evaluator)
        assert "max_tokens" not in kwargs
        assert kwargs["temperature"] == evaluator.temperature

    def test_without_override_the_llm_defaults_stay(self):
        default = _evaluator()
        overridden = _evaluator(model_params={})
        assert overridden.temperature == default.temperature
        assert overridden.max_tokens == default.max_tokens
        assert overridden.max_tokens_explicit is False

    def test_built_in_judge_ignores_the_override(self):
        default = _evaluator(model="turing_large", api_key=None)
        evaluator = _evaluator(
            model="turing_large",
            api_key=None,
            model_params={"temperature": 0, "max_tokens": 256},
        )
        assert evaluator.temperature == default.temperature
        assert evaluator.max_tokens == default.max_tokens
        assert evaluator.max_tokens_explicit is False


@pytest.mark.django_db
class TestBindingReachesJudgeCall:
    @pytest.fixture
    def template(self):
        org = Organization.objects.create(name="Judge params org")
        user = User.objects.create_user(
            email="judge-params@example.invalid",
            name="Judge params tester",
            organization=org,
        )
        ws = Workspace.objects.create(
            name="Judge params workspace", organization=org, created_by=user
        )
        template = EvalTemplate.objects.create(
            name="judge-params",
            organization=org,
            workspace=ws,
            config=dict(JUDGE_CONFIG),
            pass_threshold=0.5,
        )
        return SimpleNamespace(template=template, org=org, ws=ws)

    def _build(self, template, run_config):
        with (
            patch(
                "evaluations.engine.instance._get_credentials",
                return_value=("sk-test-not-real", "openai"),
            ),
            patch(
                "evaluations.engine.params._get_few_shot_examples",
                return_value=[],
            ),
            patch.object(LLM, "_init_client"),
        ):
            evaluator, _ = create_eval_instance(
                CustomPromptEvaluator,
                template.template,
                model="gpt-4o-mini",
                runtime_config={"run_config": run_config},
                organization_id=str(template.org.id),
                workspace_id=str(template.ws.id),
            )
        return evaluator

    def test_binding_temperature_zero_reaches_the_completion_call(self, template):
        evaluator = self._build(
            template, {"model_params": {"temperature": 0, "max_tokens": 256}}
        )
        assert isinstance(evaluator, CustomPromptEvaluator)
        kwargs = _litellm_call(evaluator)
        assert kwargs["temperature"] == 0
        assert kwargs["max_tokens"] == 256

    def test_binding_without_model_params_keeps_judge_defaults(self, template):
        evaluator = self._build(template, {"check_internet": False})
        default = _evaluator()
        assert evaluator.temperature == default.temperature
        assert evaluator.max_tokens_explicit is False


class TestReasoningEffortJudgeModelParams:
    @pytest.mark.parametrize(
        "level",
        ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
    )
    def test_accepts_all_canonical_reasoning_levels(self, level):
        assert judge_model_params({"reasoning_effort": level}) == {
            "reasoning_effort": level
        }

    def test_normalizes_case_and_whitespace_and_drops_invalid_levels(self):
        assert judge_model_params(
            {"temperature": 0.2, "max_tokens": 512, "reasoning_effort": " High "}
        ) == {
            "temperature": 0.2,
            "max_tokens": 512,
            "reasoning_effort": "high",
        }
        assert judge_model_params({"reasoning_effort": "ultra"}) == {}
        assert judge_model_params({"reasoning_effort": ""}) == {}
        assert judge_model_params({"reasoning_effort": True}) == {}
        assert judge_model_params({"reasoning_effort": 3}) == {}

    def test_runtime_allowed_keys_cover_both_custom_prompt_and_agent_evaluators(self):
        for eval_type_id in ("CustomPromptEvaluator", "AgentEvaluator"):
            assert "model_params" in _RUNTIME_ALLOWED_KEYS[eval_type_id]
            assert "reasoning_effort" in _RUNTIME_ALLOWED_KEYS[eval_type_id]


class TestEvaluatorReasoningEffortForwarding:
    def test_gateway_call_forwards_reasoning_effort(self):
        evaluator = _evaluator(
            model="claude-opus-4-6",
            api_key=None,
            model_params={
                "temperature": 0.2,
                "max_tokens": 512,
                "reasoning_effort": "max",
            },
        )
        kwargs = _gateway_call(evaluator)
        assert kwargs["reasoning_effort"] == "max"
        assert kwargs["max_tokens"] == 512

    def test_gateway_call_omits_reasoning_effort_when_unset(self):
        evaluator = _evaluator(model="claude-opus-4-6", api_key=None)
        kwargs = _gateway_call(evaluator)
        assert "reasoning_effort" not in kwargs

    def test_managed_route_call_forwards_reasoning_effort(self):
        evaluator = _evaluator(
            model="claude-opus-4-6",
            api_key=None,
            reasoning_effort="high",
        )
        captured: dict = {}

        def _fake_managed(payload):
            captured.update(payload)
            return _response()

        with (
            patch.object(evaluator, "_managed_route_active", return_value=True),
            patch.object(
                evaluator, "_managed_route_completion", side_effect=_fake_managed
            ),
            patch.object(
                evaluator,
                "_managed_route_content",
                return_value='{"result": "Pass", "explanation": "ok"}',
            ),
        ):
            evaluator.call_llm(prompt=PROMPT, provider="anthropic")

        assert captured["reasoning_effort"] == "high"
        assert captured["model"] == "claude-opus-4-6"

    def test_direct_litellm_openai_reasoning_swaps_max_tokens_and_drops_temperature(
        self,
    ):
        evaluator = _evaluator(
            model="gpt-5.2",
            model_params={
                "temperature": 0.2,
                "max_tokens": 1024,
                "reasoning_effort": "high",
            },
        )
        kwargs = _litellm_call(evaluator)
        assert kwargs["reasoning_effort"] == "high"
        assert kwargs["max_completion_tokens"] == 1024
        assert "max_tokens" not in kwargs
        assert "temperature" not in kwargs

    def test_direct_litellm_openai_reasoning_none_keeps_temperature(self):
        evaluator = _evaluator(
            model="gpt-5.2",
            model_params={
                "temperature": 0.2,
                "max_tokens": 512,
                "reasoning_effort": "none",
            },
        )
        kwargs = _litellm_call(evaluator)
        assert kwargs["reasoning_effort"] == "none"
        assert kwargs["max_completion_tokens"] == 512
        assert kwargs["temperature"] == 0.2

    def test_direct_litellm_claude_reasoning_drops_non_unit_temperature(self):
        with patch.object(LLM, "_init_client"):
            evaluator = CustomPromptEvaluator(
                rule_prompt="Is {{input}} polite?",
                model="claude-opus-4-6",
                api_key="sk-ant-test",
                provider="anthropic",
                model_params={"temperature": 0.2, "reasoning_effort": "max"},
            )
        with (
            _quiet_accounting(evaluator),
            patch("agentic_eval.core.llm.llm.check_litellm_payload_credentials"),
            patch(
                "agentic_eval.core.llm.llm.guarded_litellm_client",
                side_effect=_no_client_kwargs,
            ),
            patch(
                "agentic_eval.core.llm.llm.litellm.completion",
                return_value=_response(),
            ) as completion,
        ):
            evaluator.call_llm(prompt=PROMPT, provider="anthropic")
        kwargs = completion.call_args.kwargs
        assert kwargs["reasoning_effort"] == "max"
        assert "temperature" not in kwargs

    def test_top_level_reasoning_effort_overrides_model_params_value(self):
        evaluator = _evaluator(
            model="gpt-5.2",
            model_params={"reasoning_effort": "low"},
            reasoning_effort="xhigh",
        )
        assert evaluator.reasoning_effort == "xhigh"

    def test_turing_judge_ignores_reasoning_effort(self):
        evaluator = _evaluator(
            model="turing_large",
            api_key=None,
            model_params={"reasoning_effort": "high"},
            reasoning_effort="max",
        )
        assert evaluator.reasoning_effort is None

    @pytest.mark.parametrize("model", ["protect", "protect_flash"])
    def test_protect_judge_ignores_model_params_and_reasoning_effort(self, model):
        evaluator = _evaluator(
            model=model,
            api_key=None,
            model_params={
                "temperature": 0.7,
                "max_tokens": 256,
                "reasoning_effort": "high",
            },
            reasoning_effort="max",
        )
        assert evaluator._is_protect is True
        assert evaluator.reasoning_effort is None
        assert evaluator.temperature != 0.7
        assert evaluator.max_tokens != 256

    def test_gateway_call_strips_reasoning_effort_for_gpt_4o(self):
        evaluator = _evaluator(
            model="gpt-4o",
            api_key=None,
            model_params={"reasoning_effort": "high"},
        )
        kwargs = _gateway_call(evaluator)
        assert "reasoning_effort" not in kwargs

    def test_managed_route_strips_reasoning_effort_for_gpt_4o(self):
        evaluator = _evaluator(
            model="gpt-4o",
            api_key=None,
            reasoning_effort="high",
        )
        captured: dict = {}

        def _fake_managed(payload):
            captured.update(payload)
            return {"choices": [{"message": {"content": "ok"}}]}

        with (
            patch.object(evaluator, "_managed_route_active", return_value=True),
            patch.object(
                evaluator, "_managed_route_completion", side_effect=_fake_managed
            ),
            patch.object(evaluator, "_managed_route_content", return_value="ok"),
        ):
            evaluator.call_llm(prompt=PROMPT, provider="openai")

        assert captured["model"] == "gpt-4o"
        assert "reasoning_effort" not in captured

    def test_prepare_completion_payload_uses_override_model_not_self_model_name(self):
        evaluator = _evaluator(
            model="claude-opus-4-6",
            reasoning_effort="max",
        )
        payload = evaluator._prepare_completion_payload(
            messages=PROMPT,
            response_format=None,
            model="gpt-4o",
        )
        assert payload["model"] == "gpt-4o"
        assert "reasoning_effort" not in payload

    def test_direct_litellm_groq_qwen3_32b_maps_effort_to_default_using_call_provider(
        self,
    ):
        with patch.object(LLM, "_init_client"):
            evaluator = CustomPromptEvaluator(
                rule_prompt="Is {{input}} polite?",
                model="qwen/qwen3-32b",
                api_key="gsk-test",
                provider=None,
                model_params={"reasoning_effort": "high"},
            )
        with (
            _quiet_accounting(evaluator),
            patch("agentic_eval.core.llm.llm.check_litellm_payload_credentials"),
            patch(
                "agentic_eval.core.llm.llm.guarded_litellm_client",
                side_effect=_no_client_kwargs,
            ),
            patch(
                "agentic_eval.core.llm.llm.litellm.completion",
                return_value=_response(),
            ) as completion,
        ):
            evaluator.call_llm(prompt=PROMPT, provider="groq")
        kwargs = completion.call_args.kwargs
        assert kwargs["reasoning_effort"] == "default"

    @pytest.mark.parametrize(
        "model,effort",
        [
            ("gpt-4o", "high"),
            ("o1-mini", "high"),
            ("o3", "max"),
            ("gpt-5", "max"),
        ],
    )
    def test_direct_litellm_omits_unsupported_model_or_effort_level(
        self, model, effort
    ):
        evaluator = _evaluator(
            model=model,
            model_params={
                "temperature": 0.2,
                "max_tokens": 512,
                "reasoning_effort": effort,
            },
        )
        kwargs = _litellm_call(evaluator)
        assert "reasoning_effort" not in kwargs
        assert kwargs["max_tokens"] == 512
        assert kwargs["temperature"] == 0.2


class TestAgentEvaluatorAndFalconReasoningEffort:
    def test_agent_evaluator_stores_and_respects_turing_fixed_settings(self):
        from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

        custom = AgentEvaluator(
            rule_prompt="Check {{input}}",
            model="claude-opus-4-6",
            model_params={
                "temperature": 0.3,
                "max_tokens": 4096,
                "reasoning_effort": "max",
            },
        )
        assert custom.reasoning_effort == "max"
        assert custom._model_params == {
            "temperature": 0.3,
            "max_tokens": 4096,
            "reasoning_effort": "max",
        }

        overridden = AgentEvaluator(
            rule_prompt="Check {{input}}",
            model="claude-opus-4-6",
            model_params={"reasoning_effort": "low"},
            reasoning_effort="high",
        )
        assert overridden.reasoning_effort == "high"

        turing = AgentEvaluator(
            rule_prompt="Check {{input}}",
            model="turing_large",
            model_params={"temperature": 0.0, "reasoning_effort": "high"},
            reasoning_effort="max",
        )
        assert turing.reasoning_effort is None
        assert turing._model_params == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "effort", ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
    )
    async def test_falcon_managed_stream_forwards_reasoning_effort_for_falcon_ai(
        self, effort, monkeypatch
    ):
        from ee.falcon_ai.llm_client import FalconLLMClient

        # Even if FALCON_AI_PROVIDER is set to a non-reasoning provider in env,
        # the managed falcon_ai alias must still forward canonical reasoning_effort.
        monkeypatch.setenv("FALCON_AI_PROVIDER", "turing")
        captured: dict = {}

        async def _fake_stream(payload):
            captured.update(payload)
            yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}

        client = FalconLLMClient(reasoning_effort=effort)
        assert client.use_managed_gateway is True
        assert client.model == "falcon_ai"
        with patch(
            "ee.licensing.managed_ai.stream_chat_completion", side_effect=_fake_stream
        ):
            chunks = [c async for c in client._stream_managed(PROMPT)]
        assert len(chunks) == 1
        assert captured["model"] == "falcon_ai"
        assert captured["reasoning_effort"] == effort

    @pytest.mark.asyncio
    async def test_falcon_managed_stream_omits_reasoning_effort_when_unset_on_falcon_ai(
        self,
    ):
        from ee.falcon_ai.llm_client import FalconLLMClient

        captured: dict = {}

        async def _fake_stream(payload):
            captured.update(payload)
            yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}

        client = FalconLLMClient(model="falcon_ai", reasoning_effort=None)
        with patch(
            "ee.licensing.managed_ai.stream_chat_completion", side_effect=_fake_stream
        ):
            chunks = [c async for c in client._stream_managed(PROMPT)]
        assert len(chunks) == 1
        assert captured["model"] == "falcon_ai"
        assert "reasoning_effort" not in captured

    @pytest.mark.asyncio
    async def test_falcon_openai_stream_forwards_reasoning_and_handles_o_series(self):
        from ee.falcon_ai.llm_client import FalconLLMClient

        captured: dict = {}

        class _FakeResp:
            status_code = 200

            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield "data: [DONE]"

        class _FakeStreamCtx:
            async def __aenter__(self):
                return _FakeResp()

            async def __aexit__(self, *args):
                return False

        class _FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, json=None, headers=None):
                captured["json"] = json
                return _FakeStreamCtx()

        client = FalconLLMClient(
            provider="openai",
            model="gpt-5.2",
            max_tokens=2048,
            temperature=0.2,
            reasoning_effort="high",
            api_key="sk-test",
            require_explicit_credentials=True,
        )
        with patch("ee.falcon_ai.llm_client.httpx.AsyncClient", _FakeAsyncClient):
            _ = [c async for c in client._stream_openai(PROMPT)]

        assert captured["json"]["reasoning_effort"] == "high"
        assert captured["json"]["max_completion_tokens"] == 2048
        assert "max_tokens" not in captured["json"]
        assert "temperature" not in captured["json"]

    @pytest.mark.asyncio
    async def test_falcon_anthropic_stream_emits_output_config_effort(self):
        from ee.falcon_ai.llm_client import FalconLLMClient

        captured: dict = {}

        class _FakeResp:
            status_code = 200

            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield "data: [DONE]"

        class _FakeStreamCtx:
            async def __aenter__(self):
                return _FakeResp()

            async def __aexit__(self, *args):
                return False

        class _FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, json=None, headers=None):
                captured["json"] = json
                return _FakeStreamCtx()

        client = FalconLLMClient(
            provider="anthropic",
            model="claude-opus-4-6",
            reasoning_effort="max",
            api_key="sk-ant-test",
            require_explicit_credentials=True,
        )
        with patch("ee.falcon_ai.llm_client.httpx.AsyncClient", _FakeAsyncClient):
            _ = [c async for c in client._stream_anthropic(PROMPT)]

        assert captured["json"]["output_config"] == {"effort": "max"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "model,effort,expect_max_completion,expect_keep_temp",
        [
            ("gpt-4o", "high", False, True),
            ("gpt-5-chat", "high", True, True),
            ("gpt-5-chat-latest", "medium", True, True),
            ("o1-mini", "high", True, False),
            ("o1-mini-2024-09-12", "medium", True, False),
            ("o3", "max", True, False),
            ("gpt-5", "max", True, False),
            ("gpt-5.2", None, True, False),
            ("gpt-5.4", None, True, False),
            ("gpt-5.6", None, True, False),
        ],
    )
    async def test_falcon_openai_stream_omits_unsupported_or_auto_effort_and_rewrites_tokens(
        self, model, effort, expect_max_completion, expect_keep_temp
    ):
        from ee.falcon_ai.llm_client import FalconLLMClient

        captured: dict = {}

        class _FakeResp:
            status_code = 200

            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield "data: [DONE]"

        class _FakeStreamCtx:
            async def __aenter__(self):
                return _FakeResp()

            async def __aexit__(self, *args):
                return False

        class _FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, json=None, headers=None):
                captured["json"] = json
                return _FakeStreamCtx()

        client = FalconLLMClient(
            provider="openai",
            model=model,
            max_tokens=1024,
            temperature=0.3,
            reasoning_effort=effort,
            api_key="sk-test",
            require_explicit_credentials=True,
        )
        with patch("ee.falcon_ai.llm_client.httpx.AsyncClient", _FakeAsyncClient):
            _ = [c async for c in client._stream_openai(PROMPT)]

        assert "reasoning_effort" not in captured["json"]
        if expect_max_completion:
            assert captured["json"]["max_completion_tokens"] == 1024
            assert "max_tokens" not in captured["json"]
        else:
            assert captured["json"]["max_tokens"] == 1024
            assert "max_completion_tokens" not in captured["json"]
        if expect_keep_temp:
            assert captured["json"]["temperature"] == 0.3
        else:
            assert "temperature" not in captured["json"]

    @pytest.mark.asyncio
    async def test_falcon_openai_stream_preserves_temperature_for_effort_none_or_temp_one(
        self,
    ):
        from ee.falcon_ai.llm_client import FalconLLMClient

        captured_calls: list[dict] = []

        class _FakeResp:
            status_code = 200

            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield "data: [DONE]"

        class _FakeStreamCtx:
            async def __aenter__(self):
                return _FakeResp()

            async def __aexit__(self, *args):
                return False

        class _FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, json=None, headers=None):
                captured_calls.append(json)
                return _FakeStreamCtx()

        client_none = FalconLLMClient(
            provider="openai",
            model="gpt-5.2",
            max_tokens=1024,
            temperature=0.2,
            reasoning_effort="none",
            api_key="sk-test",
            require_explicit_credentials=True,
        )
        client_temp_one = FalconLLMClient(
            provider="openai",
            model="gpt-5.2",
            max_tokens=1024,
            temperature=1.0,
            reasoning_effort=None,
            api_key="sk-test",
            require_explicit_credentials=True,
        )
        with patch("ee.falcon_ai.llm_client.httpx.AsyncClient", _FakeAsyncClient):
            _ = [c async for c in client_none._stream_openai(PROMPT)]
            _ = [c async for c in client_temp_one._stream_openai(PROMPT)]

        assert captured_calls[0]["reasoning_effort"] == "none"
        assert captured_calls[0]["max_completion_tokens"] == 1024
        assert "max_tokens" not in captured_calls[0]
        assert captured_calls[0]["temperature"] == 0.2

        assert "reasoning_effort" not in captured_calls[1]
        assert captured_calls[1]["max_completion_tokens"] == 1024
        assert "max_tokens" not in captured_calls[1]
        assert captured_calls[1]["temperature"] == 1.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "provider,model",
        [
            (None, "turing_large"),
            (None, "turing_small"),
            (None, "protect"),
            (None, "protect_flash"),
            ("openai", "gpt-4o"),
            ("openai", "gpt-5-chat"),
            ("openai", "gpt-5-chat-latest"),
        ],
    )
    async def test_falcon_managed_stream_strips_reasoning_effort_for_non_reasoning_models(
        self, provider, model
    ):
        from ee.falcon_ai.llm_client import FalconLLMClient

        captured: dict = {}

        async def _fake_stream(payload):
            captured.update(payload)
            yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}

        client = FalconLLMClient(
            provider=provider, model=model, reasoning_effort="high"
        )
        with patch(
            "ee.licensing.managed_ai.stream_chat_completion", side_effect=_fake_stream
        ):
            _ = [c async for c in client._stream_managed(PROMPT)]
        assert captured["model"] == model
        assert "reasoning_effort" not in captured

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "model,effort",
        [
            ("gpt-5.6", "max"),
            ("gpt-5.6", None),
            ("gpt-5.6-sol", "max"),
            ("gpt-5.6-sol", "none"),
            ("gpt-6-sol", "high"),
            ("gpt-6-sol", None),
            ("gpt-6-luna", "high"),
            ("gpt-6-luna", None),
        ],
    )
    async def test_falcon_openai_stream_tools_only_with_none_sends_none_with_tools(
        self, model, effort
    ):
        from ee.falcon_ai.llm_client import FalconLLMClient

        captured_calls: list[dict] = []

        class _FakeResp:
            status_code = 200

            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield "data: [DONE]"

        class _FakeStreamCtx:
            async def __aenter__(self):
                return _FakeResp()

            async def __aexit__(self, *args):
                return False

        class _FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, json=None, headers=None):
                captured_calls.append(json)
                return _FakeStreamCtx()

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Lookup",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        client = FalconLLMClient(
            provider="openai",
            model=model,
            max_tokens=2048,
            temperature=0.2,
            reasoning_effort=effort,
            api_key="sk-test",
            require_explicit_credentials=True,
        )
        with patch("ee.falcon_ai.llm_client.httpx.AsyncClient", _FakeAsyncClient):
            _ = [c async for c in client._stream_openai(PROMPT)]
            _ = [c async for c in client._stream_openai(PROMPT, tools=tools)]

        # Without tools: requested effort is respected (or omitted when Auto),
        # and max_completion_tokens is always applied.
        assert captured_calls[0]["max_completion_tokens"] == 2048
        assert "max_tokens" not in captured_calls[0]
        if effort is None:
            assert "reasoning_effort" not in captured_calls[0]
            assert "temperature" not in captured_calls[0]
        else:
            assert captured_calls[0]["reasoning_effort"] == effort
            if effort == "none":
                assert captured_calls[0]["temperature"] == 0.2
            else:
                assert "temperature" not in captured_calls[0]

        # With tools on ToolsOnlyWithNone models: must send reasoning_effort="none"
        # (OpenAI refuses tools when effort is omitted; Azure also accepts "none").
        assert captured_calls[1]["reasoning_effort"] == "none"
        assert captured_calls[1]["max_completion_tokens"] == 2048
        assert "max_tokens" not in captured_calls[1]
        assert captured_calls[1]["temperature"] == 0.2
        assert captured_calls[1]["tools"] == tools

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "model,effort,expect_effort",
        [
            ("gpt-5.4", "high", None),
            ("gpt-5.4-mini", "high", None),
            ("gpt-5.4", None, None),
            ("gpt-5.4", "none", "none"),
            ("gpt-5.5", "high", None),
            ("gpt-5.5", None, None),
            ("gpt-5.5", "none", "none"),
        ],
    )
    async def test_falcon_openai_stream_tools_without_effort_omits_active_effort(
        self, model, effort, expect_effort
    ):
        from ee.falcon_ai.llm_client import FalconLLMClient

        captured: dict = {}

        class _FakeResp:
            status_code = 200

            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield "data: [DONE]"

        class _FakeStreamCtx:
            async def __aenter__(self):
                return _FakeResp()

            async def __aexit__(self, *args):
                return False

        class _FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, json=None, headers=None):
                captured["json"] = json
                return _FakeStreamCtx()

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Lookup",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        client = FalconLLMClient(
            provider="openai",
            model=model,
            max_tokens=2048,
            temperature=0.2,
            reasoning_effort=effort,
            api_key="sk-test",
            require_explicit_credentials=True,
        )
        with patch("ee.falcon_ai.llm_client.httpx.AsyncClient", _FakeAsyncClient):
            _ = [c async for c in client._stream_openai(PROMPT, tools=tools)]

        assert captured["json"]["max_completion_tokens"] == 2048
        assert "max_tokens" not in captured["json"]
        assert captured["json"]["tools"] == tools
        if expect_effort is None:
            assert "reasoning_effort" not in captured["json"]
            assert "temperature" not in captured["json"]
        else:
            assert captured["json"]["reasoning_effort"] == expect_effort
            assert captured["json"]["temperature"] == 0.2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "model",
        [
            "gpt-6-astra",
            "gpt-6.1-sol",
            "gpt-6.1-terra",
            "gpt-6.2-sol",
            "gpt-6.2-astra",
            "gpt-6.3-astra",
            "gpt-5.4-pro",
            "gpt-5.5-pro",
            "gpt-5.6-pro",
            "gpt-5.6-sol-pro",
            "gpt-6-sol-pro",
            "gpt-6-luna-pro",
            "gpt-6.1-terra-pro",
        ],
    )
    async def test_falcon_openai_stream_responses_only_models_refuse_direct_tools_cleanly(
        self, model
    ):
        from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
        from ee.falcon_ai.llm_client import FalconLLMClient

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Lookup",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        client = FalconLLMClient(
            provider="openai",
            model=model,
            max_tokens=2048,
            temperature=0.2,
            reasoning_effort="high",
            api_key="sk-test",
            require_explicit_credentials=True,
        )
        with (
            patch("ee.falcon_ai.llm_client.httpx.AsyncClient") as http_client_cls,
            pytest.raises(
                ProviderRequestRefusalError, match="Responses API"
            ) as exc_info,
        ):
            _ = [c async for c in client._stream_openai(PROMPT, tools=tools)]
        assert exc_info.value.status_code == 400
        http_client_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_falcon_openai_stream_responses_only_allows_no_tools_and_gateway_tools(
        self,
    ):
        from ee.falcon_ai.llm_client import FalconLLMClient

        captured_calls: list[dict] = []

        class _FakeResp:
            status_code = 200

            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield "data: [DONE]"

        class _FakeStreamCtx:
            async def __aenter__(self):
                return _FakeResp()

            async def __aexit__(self, *args):
                return False

        class _FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, json=None, headers=None):
                captured_calls.append(json)
                return _FakeStreamCtx()

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Lookup",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        # Direct OpenAI without tools still works on Chat Completions
        direct_client = FalconLLMClient(
            provider="openai",
            model="gpt-6-astra",
            max_tokens=2048,
            temperature=0.2,
            reasoning_effort="high",
            api_key="sk-test",
            require_explicit_credentials=True,
        )
        # Gateway-routed client forwards tools + effort cleanly (gateway translates to /v1/responses)
        gateway_client = FalconLLMClient(
            provider="openai",
            model="gpt-6-astra",
            max_tokens=2048,
            temperature=0.2,
            reasoning_effort="high",
            api_url="http://agentcc-gateway:8080",
            api_key="internal-key",
            require_explicit_credentials=False,
        )
        with patch("ee.falcon_ai.llm_client.httpx.AsyncClient", _FakeAsyncClient):
            _ = [c async for c in direct_client._stream_openai(PROMPT)]
            _ = [c async for c in gateway_client._stream_openai(PROMPT, tools=tools)]

        assert captured_calls[0]["reasoning_effort"] == "high"
        assert captured_calls[0]["max_completion_tokens"] == 2048
        assert "temperature" not in captured_calls[0]
        assert captured_calls[1]["reasoning_effort"] == "high"
        assert captured_calls[1]["tools"] == tools

    @pytest.mark.asyncio
    async def test_falcon_openai_stream_groq_qwen3_32b_maps_effort_to_default(self):
        from ee.falcon_ai.llm_client import FalconLLMClient

        captured: dict = {}

        class _FakeResp:
            status_code = 200

            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield "data: [DONE]"

        class _FakeStreamCtx:
            async def __aenter__(self):
                return _FakeResp()

            async def __aexit__(self, *args):
                return False

        class _FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, json=None, headers=None):
                captured["json"] = json
                return _FakeStreamCtx()

        client = FalconLLMClient(
            provider="groq",
            model="qwen/qwen3-32b",
            max_tokens=1024,
            temperature=0.2,
            reasoning_effort="high",
            api_key="gsk-test",
            require_explicit_credentials=True,
        )
        with patch("ee.falcon_ai.llm_client.httpx.AsyncClient", _FakeAsyncClient):
            _ = [c async for c in client._stream_openai(PROMPT)]
        assert captured["json"]["reasoning_effort"] == "default"

    def test_agent_evaluator_propagates_direct_openai_responses_only_refusal_to_user(
        self,
    ):
        from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
        from ee.evals.llm.agent_evaluator.evaluator import (
            USER_FACING_EVAL_FAILED,
            AgentEvaluator,
            GradingError,
            ProviderRefusedGradingError,
        )
        from model_hub.views.utils.evals import failed_evaluation_reason

        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}",
            model="gpt-6-astra",
            agent_mode="agent",
            reasoning_effort="high",
        )
        fake_tool = {
            "type": "function",
            "function": {
                "name": "lookup",
                "description": "Lookup",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        from ai_tools.base import ToolContext

        with (
            patch("ee.falcon_ai.llm_client.httpx.AsyncClient") as http_client_cls,
            patch.object(
                evaluator,
                "_build_tool_context",
                return_value=ToolContext(user=None, organization=None, workspace=None),
            ),
            patch(
                "ee.falcon_ai.agent.AgentLoop._tools_as_openai_format",
                return_value=[fake_tool],
            ),
            pytest.raises(
                ProviderRefusedGradingError, match="Responses API"
            ) as exc_info,
        ):
            evaluator._run_agent(
                "Evaluate this response.",
                llm_override={
                    "provider": "openai",
                    "model": "gpt-6-astra",
                    "api_url": "https://api.openai.com",
                    "api_key": "sk-test",
                    "reasoning_effort": "high",
                    "require_explicit_credentials": True,
                },
            )

        err = exc_info.value
        assert isinstance(err, ProviderRequestRefusalError)
        assert isinstance(err, GradingError)
        assert err.status_code == 400
        assert "gpt-6-astra" in str(err)
        reason = failed_evaluation_reason(err)
        assert reason == str(err)
        assert reason != USER_FACING_EVAL_FAILED
        http_client_cls.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("api_url", "force_empty_url", "model", "effort", "expect_effort"),
        [
            # Direct OpenAI explicit URL
            ("https://api.openai.com", False, "gpt-5.6", "high", "none"),
            ("https://api.openai.com/v1", False, "gpt-5.4", "high", None),
            # Empty default OpenAI URL
            (None, True, "gpt-5.6", "high", "none"),
            # Azure OpenAI (*.openai.azure.com & *.cognitiveservices.azure.com)
            (
                "https://my-res.openai.azure.com/openai/v1",
                False,
                "gpt-6.1-terra",
                "high",
                "none",
            ),
            (
                "https://my-res.cognitiveservices.azure.com/openai/v1",
                False,
                "gpt-6.1-terra",
                "high",
                "none",
            ),
            (
                "https://my-res.openai.azure.com/openai/v1",
                False,
                "gpt-5.4",
                "high",
                "high",
            ),
            (
                "https://my-res.cognitiveservices.azure.com/openai/v1",
                False,
                "gpt-5.5",
                "high",
                "high",
            ),
            (
                "https://my-res.openai.azure.com/openai/v1",
                False,
                "gpt-5.6",
                "high",
                None,
            ),
            # Saved Gateway key (require_explicit_credentials=True) -> untouched
            ("http://agentcc-gateway:8080", False, "gpt-6-astra", "high", "high"),
            ("http://agentcc-gateway:8080", False, "gpt-5.6", "max", "max"),
            (
                "https://gw.futureagi.test/v1",
                False,
                "gpt-6-astra",
                "high",
                "high",
            ),
            # Custom OpenAI-compatible proxy URL -> untouched
            ("https://llm-proxy.corp.example/v1", False, "gpt-6-astra", "high", "high"),
            ("https://llm-proxy.corp.example/v1", False, "gpt-5.6", "max", "max"),
            ("https://llm-proxy.corp.example/v1", False, "gpt-5.4", "high", "high"),
            # Spoofed lookalike hostnames must NOT trigger OpenAI/Azure rewrites
            (
                "https://api.openai.com.evil.example/v1",
                False,
                "gpt-6-astra",
                "high",
                "high",
            ),
            (
                "https://openai.azure.com.evil.example/v1",
                False,
                "gpt-6-astra",
                "high",
                "high",
            ),
        ],
    )
    async def test_falcon_openai_stream_tool_route_targets_openai_azure_gateway_and_proxy(
        self, api_url, force_empty_url, model, effort, expect_effort, monkeypatch
    ):
        from ee.falcon_ai.llm_client import FalconLLMClient

        monkeypatch.setenv("AGENTCC_GATEWAY_URL", "https://gw.futureagi.test")
        captured: dict = {}

        class _FakeResp:
            status_code = 200

            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield "data: [DONE]"

        class _FakeStreamCtx:
            async def __aenter__(self):
                return _FakeResp()

            async def __aexit__(self, *args):
                return False

        class _FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, json=None, headers=None):
                captured["json"] = json
                captured["headers"] = headers
                return _FakeStreamCtx()

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Lookup",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        client = FalconLLMClient(
            provider="openai",
            model=model,
            max_tokens=2048,
            temperature=0.2,
            reasoning_effort=effort,
            api_url=api_url,
            api_key="sk-saved-key",
            require_explicit_credentials=True,
        )
        if force_empty_url:
            client.api_url = ""

        with patch("ee.falcon_ai.llm_client.httpx.AsyncClient", _FakeAsyncClient):
            _ = [c async for c in client._stream_openai(PROMPT, tools=tools)]

        if expect_effort is None:
            assert "reasoning_effort" not in captured["json"]
        else:
            assert captured["json"]["reasoning_effort"] == expect_effort
        assert captured["json"]["tools"] == tools
        assert "x-agentcc-include-metadata" not in captured["headers"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("api_url", "force_empty_url", "model", "expected_vendor"),
        [
            ("https://api.openai.com/v1", False, "gpt-6.1-terra", "OpenAI"),
            (None, True, "gpt-6-astra", "OpenAI"),
            (
                "https://my-res.openai.azure.com/openai/v1",
                False,
                "gpt-6-astra",
                "Azure OpenAI",
            ),
            (
                "https://my-res.cognitiveservices.azure.com/openai/v1",
                False,
                "gpt-6.1-sol",
                "Azure OpenAI",
            ),
            (
                "https://my-res.openai.azure.com/openai/v1",
                False,
                "gpt-5.6-sol-pro",
                "Azure OpenAI",
            ),
            (
                "https://my-res.openai.azure.com/openai/v1",
                False,
                "gpt-6-sol-pro",
                "Azure OpenAI",
            ),
            (
                "https://my-res.openai.azure.com/openai/v1",
                False,
                "o3-pro",
                "Azure OpenAI",
            ),
        ],
    )
    async def test_falcon_openai_stream_direct_openai_and_azure_refuse_responses_only_models(
        self, api_url, force_empty_url, model, expected_vendor
    ):
        from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
        from ee.falcon_ai.llm_client import FalconLLMClient

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Lookup",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        client = FalconLLMClient(
            provider="openai",
            model=model,
            max_tokens=2048,
            temperature=0.2,
            reasoning_effort="high",
            api_url=api_url,
            api_key="sk-saved-key",
            require_explicit_credentials=True,
        )
        if force_empty_url:
            client.api_url = ""

        with (
            patch("ee.falcon_ai.llm_client.httpx.AsyncClient") as http_client_cls,
            pytest.raises(
                ProviderRequestRefusalError, match=expected_vendor
            ) as exc_info,
        ):
            _ = [c async for c in client._stream_openai(PROMPT, tools=tools)]
        assert exc_info.value.status_code == 400
        assert "Responses API" in str(exc_info.value)
        http_client_cls.assert_not_called()


@pytest.mark.django_db
class TestTemplateAndBindingReasoningEffortPropagation:
    @pytest.fixture
    def templates(self):
        org = Organization.objects.create(name="Reasoning params org")
        user = User.objects.create_user(
            email="reasoning-params@example.invalid",
            name="Reasoning params tester",
            organization=org,
        )
        ws = Workspace.objects.create(
            name="Reasoning params workspace", organization=org, created_by=user
        )
        llm_template = EvalTemplate.objects.create(
            name="llm-reasoning-template",
            organization=org,
            workspace=ws,
            model="gpt-5.2",
            config={
                **JUDGE_CONFIG,
                "model": "gpt-5.2",
                "model_params": {"temperature": 0.2, "reasoning_effort": "high"},
            },
            pass_threshold=0.5,
        )
        agent_template = EvalTemplate.objects.create(
            name="agent-reasoning-template",
            organization=org,
            workspace=ws,
            eval_type="agent",
            model="claude-opus-4-6",
            config={
                "eval_type_id": "AgentEvaluator",
                "output": "Pass/Fail",
                "required_keys": ["input"],
                "rule_prompt": "Check {{input}}",
                "model": "claude-opus-4-6",
                "model_params": {"reasoning_effort": "max"},
            },
            pass_threshold=0.5,
        )
        return SimpleNamespace(llm=llm_template, agent=agent_template, org=org, ws=ws)

    def test_template_model_params_propagate_and_binding_overrides_cleanly(
        self, templates
    ):
        with (
            patch(
                "evaluations.engine.instance._get_credentials",
                return_value=("sk-test-not-real", "openai"),
            ),
            patch(
                "evaluations.engine.params._get_few_shot_examples",
                return_value=[],
            ),
            patch.object(LLM, "_init_client"),
        ):
            inherited, _ = create_eval_instance(
                CustomPromptEvaluator,
                templates.llm,
                model="gpt-5.2",
                organization_id=str(templates.org.id),
                workspace_id=str(templates.ws.id),
            )
            assert inherited.temperature == 0.2
            assert inherited.reasoning_effort == "high"

            overridden, _ = create_eval_instance(
                CustomPromptEvaluator,
                templates.llm,
                model="gpt-5.2",
                runtime_config={
                    "run_config": {"model_params": {"reasoning_effort": "low"}}
                },
                organization_id=str(templates.org.id),
                workspace_id=str(templates.ws.id),
            )
            assert overridden.temperature == 0.2
            assert overridden.reasoning_effort == "low"

            cleared, _ = create_eval_instance(
                CustomPromptEvaluator,
                templates.llm,
                model="gpt-5.2",
                runtime_config={
                    "run_config": {"model_params": {"reasoning_effort": None}}
                },
                organization_id=str(templates.org.id),
                workspace_id=str(templates.ws.id),
            )
            assert cleared.temperature == 0.2
            assert cleared.reasoning_effort is None

            cleared_top_level, _ = create_eval_instance(
                CustomPromptEvaluator,
                templates.llm,
                model="gpt-5.2",
                runtime_config={"run_config": {"reasoning_effort": None}},
                organization_id=str(templates.org.id),
                workspace_id=str(templates.ws.id),
            )
            assert cleared_top_level.temperature == 0.2
            assert cleared_top_level.reasoning_effort is None
            # Template config must not be mutated in place
            assert templates.llm.config["model_params"]["reasoning_effort"] == "high"

            merged_and_cleared, _ = create_eval_instance(
                CustomPromptEvaluator,
                templates.llm,
                model="gpt-5.2",
                runtime_config={
                    "run_config": {
                        "model_params": {"temperature": 0.6},
                        "reasoning_effort": None,
                    }
                },
                organization_id=str(templates.org.id),
                workspace_id=str(templates.ws.id),
            )
            assert merged_and_cleared.temperature == 0.6
            assert merged_and_cleared.reasoning_effort is None

    def test_agent_evaluator_inherits_template_and_accepts_binding_reasoning_effort(
        self, templates
    ):
        from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

        inherited, _ = create_eval_instance(
            AgentEvaluator,
            templates.agent,
            model="claude-opus-4-6",
            organization_id=str(templates.org.id),
            workspace_id=str(templates.ws.id),
        )
        assert inherited.reasoning_effort == "max"

        overridden, _ = create_eval_instance(
            AgentEvaluator,
            templates.agent,
            model="claude-opus-4-6",
            runtime_config={"run_config": {"reasoning_effort": "medium"}},
            organization_id=str(templates.org.id),
            workspace_id=str(templates.ws.id),
        )
        assert overridden.reasoning_effort == "medium"

        cleared_top_level, _ = create_eval_instance(
            AgentEvaluator,
            templates.agent,
            model="claude-opus-4-6",
            runtime_config={"run_config": {"reasoning_effort": None}},
            organization_id=str(templates.org.id),
            workspace_id=str(templates.ws.id),
        )
        assert cleared_top_level.reasoning_effort is None
        assert templates.agent.config["model_params"]["reasoning_effort"] == "max"

    def test_effective_settings_distinguishes_top_level_reasoning_reset(
        self, templates
    ):
        from model_hub.services.evaluator_effective_settings import (
            InheritedSettings,
            effective_settings,
        )

        inherited_ctx = InheritedSettings(templates.llm, None, pinned=False)
        inherited_metric = SimpleNamespace(
            model="gpt-5.2",
            error_localizer=False,
            config={"mapping": {"input": "a"}, "run_config": {}},
        )
        reset_metric = SimpleNamespace(
            model="gpt-5.2",
            error_localizer=False,
            config={
                "mapping": {"input": "a"},
                "run_config": {"reasoning_effort": None},
            },
        )
        eff_inherited = effective_settings(inherited_metric, inherited_ctx)
        eff_reset = effective_settings(reset_metric, inherited_ctx)
        assert eff_inherited != eff_reset
        assert eff_reset.config["run_config"]["reasoning_effort"] is None
