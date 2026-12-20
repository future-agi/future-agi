"""Agent optimizer templates substitute plain named fields only."""

import json

import litellm
import pytest

from ee.agent_opt.generators.litellm_generator import LiteLLMGenerator
from ee.agent_opt.types import EvaluationResult, IterationHistory
from tfc.utils.named_field_template import TemplateFieldNotAllowed


class _FakeResponse:
    def __init__(self, content: str) -> None:
        message = type("Message", (), {"content": content})()
        self.choices = [type("Choice", (), {"message": message})()]


class _NoAttrProbe:
    def __getattr__(self, name: str):
        raise AssertionError(f"Attribute {name!r} must not be accessed")

    def __str__(self) -> str:
        return "probe-text"


@pytest.fixture
def bayesian_optimizer_cls():
    pytest.importorskip("optuna")
    pytest.importorskip("gepa")
    from ee.agent_opt.optimizers.bayesian_search import BayesianSearchOptimizer

    return BayesianSearchOptimizer


@pytest.fixture
def metaprompt_stepper_cls():
    pytest.importorskip("optuna")
    pytest.importorskip("gepa")
    from ee.agent_opt.optimizers.stepper import MetaPromptStepper

    return MetaPromptStepper


def test_litellm_generator_renders_plain_named_fields(monkeypatch):
    seen_messages = []

    def fake_completion(**kwargs):
        seen_messages.append(kwargs["messages"])
        return _FakeResponse("generated reply")

    monkeypatch.setattr(litellm, "completion", fake_completion)
    generator = LiteLLMGenerator("gpt-4o-mini", "Summarize: {text}")

    result = generator.generate({"text": "hello world"})

    assert result == "generated reply"
    assert seen_messages == [[{"role": "user", "content": "Summarize: hello world"}]]


@pytest.mark.parametrize(
    "template",
    [
        "{text.__class__}",
        "{text.__class__.__mro__}",
        "{text.secret}",
        "{text[0]}",
        "{text[key]}",
        "{text!r}",
        "{0}",
    ],
)
def test_litellm_generator_refuses_non_plain_template_fields(monkeypatch, template):
    def fail_completion(**kwargs):
        raise AssertionError("litellm.completion must not be called")

    monkeypatch.setattr(litellm, "completion", fail_completion)
    generator = LiteLLMGenerator("gpt-4o-mini", template)

    with pytest.raises(TemplateFieldNotAllowed):
        generator.generate({"text": "hello"})


def test_litellm_generator_does_not_traverse_object_attributes(monkeypatch):
    def fail_completion(**kwargs):
        raise AssertionError("litellm.completion must not be called")

    monkeypatch.setattr(litellm, "completion", fail_completion)
    generator = LiteLLMGenerator("gpt-4o-mini", "{item.secret}")

    with pytest.raises(TemplateFieldNotAllowed):
        generator.generate({"item": _NoAttrProbe()})


def test_bayesian_format_example_renders_plain_named_fields(bayesian_optimizer_cls):
    optimizer = bayesian_optimizer_cls(
        example_template="Q: {question}\nA: {answer}",
        synthesize_examples=False,
    )

    rendered = optimizer._format_example({"question": "What?", "answer": "42"})

    assert rendered == "Q: What?\nA: 42"


@pytest.mark.parametrize(
    "template",
    [
        "{question.__class__}",
        "{question.__class__.__mro__}",
        "{question[0]}",
        "{question[key]}",
        "{question!r}",
    ],
)
@pytest.mark.parametrize("source", ["configured", "runtime"])
def test_bayesian_format_example_falls_back_on_non_plain_fields(
    bayesian_optimizer_cls, template, source
):
    if source == "configured":
        optimizer = bayesian_optimizer_cls(
            example_template=template,
            synthesize_examples=False,
        )
    else:
        optimizer = bayesian_optimizer_cls(synthesize_examples=False)
        optimizer._runtime_example_template = template

    example = {"question": "What?", "answer": "42"}
    rendered = optimizer._format_example(example)

    assert "<class" not in rendered
    assert json.loads(rendered) == example


def test_metaprompt_stepper_renders_plain_named_fields(metaprompt_stepper_cls):
    seen_prompts = []

    def fake_teacher(meta_prompt: str, generate_kwargs: dict) -> str:
        seen_prompts.append(meta_prompt)
        return '{"improved_prompt": "p1", "hypothesis": "h"}'

    template = (
        "{current_prompt}|{other_attempts}|{annotated_results}|{task_description}"
    )
    stepper = metaprompt_stepper_cls.from_config(
        initial_prompt="p0",
        teacher_model="gpt-4.1",
        teacher_generate=fake_teacher,
        num_rounds=2,
        eval_subset_size=1,
        dataset_size=1,
        meta_prompt_template=template,
    )
    eval_result = EvaluationResult(score=0.5, reason="ok", metadata={})
    history = IterationHistory(
        prompt="p0",
        average_score=0.5,
        individual_results={"1": eval_result},
    )

    stepper.on_result(
        prompt="p0",
        score=0.5,
        metadata={
            "iteration_history": history,
            "dataset_subset": [{"call_execution_id": "1", "text": "sample"}],
            "task_description": "improve",
        },
    )

    assert len(seen_prompts) == 1
    assert seen_prompts[0].startswith("p0|N/A|")
    assert seen_prompts[0].endswith("|improve")
    assert stepper.current_prompt == "p1"


@pytest.mark.parametrize(
    "template",
    [
        "{current_prompt.__class__}",
        "{task_description.__class__.__mro__}",
        "{current_prompt[0]}",
        "{other_attempts!r}",
    ],
)
def test_metaprompt_stepper_refuses_non_plain_template_fields(
    metaprompt_stepper_cls, template
):
    called = []

    def fail_teacher(meta_prompt: str, generate_kwargs: dict) -> str:
        called.append(meta_prompt)
        raise AssertionError("teacher_generate must not be called")

    stepper = metaprompt_stepper_cls.from_config(
        initial_prompt="p0",
        teacher_model="gpt-4.1",
        teacher_generate=fail_teacher,
        num_rounds=2,
        eval_subset_size=1,
        dataset_size=1,
        meta_prompt_template=template,
    )
    eval_result = EvaluationResult(score=0.5, reason="ok", metadata={})
    history = IterationHistory(
        prompt="p0",
        average_score=0.5,
        individual_results={"1": eval_result},
    )

    with pytest.raises(TemplateFieldNotAllowed):
        stepper.on_result(
            prompt="p0",
            score=0.5,
            metadata={
                "iteration_history": history,
                "dataset_subset": [{"call_execution_id": "1", "text": "sample"}],
                "task_description": "improve",
            },
        )
    assert called == []
