"""Every optimizer's teacher calls map saved credentials by their provider.

The credentials an optimizer runs on are saved for one provider. Random
search calls LiteLLM itself; MetaPrompt, ProTeGi, PromptWizard and Bayesian
search call it through LiteLLMGenerator. On each path a saved JSON or custom
model credential is mapped into string kwargs, every credential is pinned to
the provider it was saved for, and credentials that can't be sent (no known
provider, or a model name for another provider) are refused before any call.
"""

import contextlib
import json
import re
import socket

import pytest

pytest.importorskip("optuna")  # Optional prompt-opt extras.
pytest.importorskip("gepa")

import litellm  # noqa: E402

from ee.agent_opt.datamappers import BasicDataMapper  # noqa: E402
from ee.agent_opt.generators.litellm_generator import LiteLLMGenerator  # noqa: E402
from ee.agent_opt.optimizers import (  # noqa: E402
    BayesianSearchOptimizer,
    MetaPromptOptimizer,
    PromptWizardOptimizer,
    ProTeGi,
    RandomSearchOptimizer,
    random_search,
)
from ee.agent_opt.types import EvaluationResult  # noqa: E402
from model_hub.utils.custom_model_credentials import (  # noqa: E402
    MODEL_PROVIDER_MISMATCH,
    PROVIDER_UNKNOWN,
)

SYNTHETIC_KEY = "sk-synthetic-not-a-real-key"
SYNTHETIC_BASE = "https://llm.example.test/v1"
HOSTED_MODEL = "my-hosted-model"
BASE_PROMPT = "You are a synthetic support agent."
TEACHER_REPLY = json.dumps(
    {
        "hypothesis": "synthetic",
        "improved_prompt": "Synthetic improved prompt.",
        "variations": ["Synthetic variation A.", "Synthetic variation B."],
    }
)
DATASET = [
    {"call_execution_id": "synthetic-1", "question": "Synthetic question one?"},
    {"call_execution_id": "synthetic-2", "question": "Synthetic question two?"},
]
OPTIMIZERS = ["random_search", "metaprompt", "bayesian", "protegi", "promptwizard"]


@pytest.fixture(autouse=True)
def _stub_synthetic_endpoint_dns(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "llm.example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fake_getaddrinfo)


def _json_credential():
    return {"api_key": SYNTHETIC_KEY, "api_base": SYNTHETIC_BASE}


class FakeLiteLLMResponse:
    def __init__(self, content):
        message = type("Message", (), {"content": content})()
        self.choices = [type("Choice", (), {"message": message})()]


class Grades:
    """Grades every input, with different scores so there is a worst row."""

    def evaluate(self, inputs):
        return [
            EvaluationResult(score=0.2 + 0.5 * index, reason="Synthetic grading")
            for index, _ in enumerate(inputs)
        ]


@pytest.fixture
def completions(monkeypatch):
    calls = []

    def fake_completion(**kwargs):
        calls.append(kwargs)
        return FakeLiteLLMResponse(TEACHER_REPLY)

    monkeypatch.setattr(litellm, "completion", fake_completion)
    monkeypatch.setattr(random_search, "_get_max_output_tokens", lambda _model: 1000)
    for module in (
        "ee.agent_opt.optimizers.random_search",
        "ee.agent_opt.optimizers.metaprompt",
        "ee.agent_opt.optimizers.bayesian_search",
        "ee.agent_opt.optimizers.protegi",
        "ee.agent_opt.optimizers.promptwizard",
    ):
        monkeypatch.setattr(
            f"{module}.update_agent_optimiser_run_step", lambda *a, **kw: None
        )
    return calls


def _build_optimizer(optimizer_type):
    """Mirror FixYourAgent's constructors with small synthetic budgets."""
    teacher = LiteLLMGenerator(HOSTED_MODEL, "{prompt}")
    if optimizer_type == "random_search":
        return (
            RandomSearchOptimizer(
                generator=LiteLLMGenerator(HOSTED_MODEL, BASE_PROMPT),
                teacher_model=HOSTED_MODEL,
                num_variations=2,
            ),
            {},
        )
    if optimizer_type == "metaprompt":
        return MetaPromptOptimizer(teacher_generator=teacher), {"num_rounds": 2}
    if optimizer_type == "bayesian":
        return (
            BayesianSearchOptimizer(
                teacher_model_name=HOSTED_MODEL,
                min_examples=1,
                max_examples=1,
                n_trials=1,
            ),
            {},
        )
    if optimizer_type == "protegi":
        return (
            ProTeGi(
                teacher_generator=teacher,
                beam_size=1,
                num_gradients=1,
                errors_per_gradient=1,
                prompts_per_gradient=1,
            ),
            {"num_rounds": 1},
        )
    if optimizer_type == "promptwizard":
        return (
            PromptWizardOptimizer(
                teacher_generator=teacher,
                mutate_rounds=1,
                refine_iterations=1,
                beam_size=1,
            ),
            {},
        )
    raise AssertionError(optimizer_type)


def _run(optimizer_type, api_key, api_key_provider):
    optimizer, config = _build_optimizer(optimizer_type)
    return optimizer.optimize(
        evaluator=Grades(),
        data_mapper=BasicDataMapper(
            {"agent_prompt": "generated_output", "question": "question"}
        ),
        dataset=[dict(row) for row in DATASET],
        initial_prompts=[BASE_PROMPT],
        api_key=api_key,
        api_key_provider=api_key_provider,
        **config,
    )


# LiteLLMGenerator: the teacher call of MetaPrompt, ProTeGi, PromptWizard and
# Bayesian search.
def test_generator_maps_saved_json_credential(completions):
    generator = LiteLLMGenerator(HOSTED_MODEL, "{prompt}")

    generator.generate(
        {"prompt": "improve this"},
        api_key=_json_credential(),
        api_key_provider="openai",
    )

    assert len(completions) == 1
    call = completions[0]
    assert call["model"] == f"openai/{HOSTED_MODEL}"
    assert call["api_key"] == SYNTHETIC_KEY
    assert call["api_base"] == SYNTHETIC_BASE
    assert "api_key_provider" not in call


def test_generator_pins_string_key_to_its_provider(completions):
    generator = LiteLLMGenerator("claude-sonnet-4", "{prompt}")

    generator.generate(
        {"prompt": "improve this"},
        api_key=SYNTHETIC_KEY,
        api_key_provider="anthropic",
        response_format={"type": "json_object"},
    )

    call = completions[0]
    assert call["model"] == "claude-sonnet-4"
    assert call["api_key"] == SYNTHETIC_KEY
    assert call["custom_llm_provider"] == "anthropic"
    assert call["response_format"] == {"type": "json_object"}


def test_generator_refuses_model_for_another_provider(completions):
    generator = LiteLLMGenerator("vertex_ai/gemini-2.5-pro", "{prompt}")

    with pytest.raises(ValueError, match=re.escape(MODEL_PROVIDER_MISMATCH)):
        generator.generate(
            {"prompt": "improve this"},
            api_key=SYNTHETIC_KEY,
            api_key_provider="anthropic",
        )
    assert completions == []


@pytest.mark.parametrize(
    "credential",
    [SYNTHETIC_KEY, _json_credential()],
    ids=["string-key", "json-credential"],
)
def test_generator_refuses_credential_without_provider(completions, credential):
    generator = LiteLLMGenerator(HOSTED_MODEL, "{prompt}")

    with pytest.raises(ValueError, match=re.escape(PROVIDER_UNKNOWN)):
        generator.generate({"prompt": "improve this"}, api_key=credential)
    assert completions == []


def test_generator_without_saved_credentials_is_unchanged(completions):
    LiteLLMGenerator("gpt-4o-mini", "{prompt}").generate({"prompt": "improve this"})

    call = completions[0]
    assert call["model"] == "gpt-4o-mini"
    assert call["api_key"] is None
    assert "custom_llm_provider" not in call


# Random search: its teacher call goes to LiteLLM directly.
def test_random_search_teacher_maps_saved_json_credential(completions):
    variations = random_search._generate_variations(
        BASE_PROMPT,
        2,
        HOSTED_MODEL,
        {},
        _json_credential(),
        api_key_provider="openai",
    )

    assert variations == ["Synthetic variation A.", "Synthetic variation B."]
    call = completions[0]
    assert call["model"] == f"openai/{HOSTED_MODEL}"
    assert call["api_key"] == SYNTHETIC_KEY
    assert call["api_base"] == SYNTHETIC_BASE


def test_random_search_teacher_refuses_credential_without_provider(completions):
    with pytest.raises(ValueError, match=re.escape(PROVIDER_UNKNOWN)):
        random_search._generate_variations(
            BASE_PROMPT, 2, HOSTED_MODEL, {}, _json_credential()
        )
    assert completions == []


def test_random_search_teacher_refuses_model_for_another_provider(completions):
    with pytest.raises(ValueError, match=re.escape(MODEL_PROVIDER_MISMATCH)):
        random_search._generate_variations(
            BASE_PROMPT,
            2,
            "vertex_ai/gemini-2.5-pro",
            {},
            SYNTHETIC_KEY,
            api_key_provider="anthropic",
        )
    assert completions == []


# Each optimizer, run end to end on a synthetic dataset.
@pytest.mark.parametrize("optimizer_type", OPTIMIZERS)
def test_every_teacher_call_maps_the_saved_credential(completions, optimizer_type):
    _run(optimizer_type, _json_credential(), "openai")

    assert completions, f"{optimizer_type} made no teacher call"
    for call in completions:
        assert call["model"] == f"openai/{HOSTED_MODEL}"
        assert call["api_key"] == SYNTHETIC_KEY
        assert call["api_base"] == SYNTHETIC_BASE
        assert "api_key_provider" not in call


@pytest.mark.parametrize("optimizer_type", OPTIMIZERS)
def test_no_teacher_call_without_the_credentials_provider(completions, optimizer_type):
    # Optimizers that retry or skip a failed teacher call carry on without
    # it; the others stop with the refusal. None of them calls LiteLLM.
    with contextlib.suppress(ValueError):
        _run(optimizer_type, _json_credential(), None)

    assert completions == []
