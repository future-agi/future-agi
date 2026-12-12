"""Tests for binding run_config.model precedence in create_eval_instance and Levenshtein scoring."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from evaluations.engine.instance import create_eval_instance


def test_create_eval_instance_applies_binding_run_config_model_before_prepare_eval_config():
    eval_template = SimpleNamespace(
        id=uuid4(),
        name="custom_judge",
        organization=SimpleNamespace(id=uuid4()),
        workspace=SimpleNamespace(id=uuid4()),
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "model": "gpt-4o-mini",
            "rule_prompt": "Rate {{output}}",
        },
        pass_threshold=0.5,
    )
    captured = {}

    def _fake_prepare_eval_config(**kwargs):
        captured["model"] = kwargs["model"]
        return {"model": kwargs["model"], "rule_prompt": "Rate {{output}}"}, None

    fake_evaluator_cls = MagicMock(return_value=SimpleNamespace(name="fake"))

    with (
        patch(
            "evaluations.engine.instance.prepare_eval_config",
            side_effect=_fake_prepare_eval_config,
        ),
        patch(
            "evaluations.engine.version_switch.build_from_version_enabled",
            return_value=False,
        ),
    ):
        instance, _ = create_eval_instance(
            fake_evaluator_cls,
            eval_template=eval_template,
            config={},
            runtime_config={
                "run_config": {"model": "openrouter/anthropic/claude-3.5-sonnet"}
            },
            use_working_copy=True,
        )

    assert instance is not None
    assert captured["model"] == "openrouter/anthropic/claude-3.5-sonnet"


def test_levenshtein_similarity_deterministic_scoring():
    from agentic_eval.core_evals.fi_evals.function.wrapper import (
        LevenshteinSimilarity,
    )

    evaluator = LevenshteinSimilarity()
    exact = evaluator.run(output="hello world", expected="hello world")
    partial = evaluator.run(output="hello world", expected="hello")

    assert exact.eval_results[0]["metrics"][0]["value"] == 1.0
    assert 0.0 < partial.eval_results[0]["metrics"][0]["value"] < 1.0
