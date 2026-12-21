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
        patch.object(evaluator, "_update_token_usage"),
        patch.object(evaluator, "_update_cost"),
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
