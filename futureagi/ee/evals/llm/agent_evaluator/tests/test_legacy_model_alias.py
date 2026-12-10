"""Tests for translating legacy short Turing model names in AgentEvaluator."""

import pytest

from agentic_eval.core.utils.model_config import ModelConfig, ModelConfigs
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator


@pytest.mark.parametrize(
    ("legacy_alias", "expected_model", "expected_cfg"),
    [
        ("small", "turing_small", ModelConfigs.TURING_SMALL),
        ("large", "turing_large", ModelConfigs.TURING_LARGE),
        ("flash", "turing_flash", ModelConfigs.TURING_FLASH),
    ],
)
def test_agent_evaluator_normalizes_legacy_turing_aliases(
    legacy_alias: str,
    expected_model: str,
    expected_cfg: ModelConfig,
) -> None:
    evaluator = AgentEvaluator(rule_prompt="x", model=legacy_alias)

    assert evaluator._model == expected_model
    assert evaluator._model_cfg == expected_cfg
    assert evaluator._is_turing is True
    assert evaluator._is_protect is False
    assert evaluator._effective_model == expected_model


def test_agent_evaluator_keeps_canonical_turing_model() -> None:
    evaluator = AgentEvaluator(rule_prompt="x", model="turing_large")

    assert evaluator._model == "turing_large"
    assert evaluator._model_cfg == ModelConfigs.TURING_LARGE
    assert evaluator._is_turing is True
    assert evaluator._is_protect is False
    assert evaluator._effective_model == "turing_large"


@pytest.mark.parametrize("model", ["gpt-4o", None])
def test_agent_evaluator_leaves_non_alias_models_unchanged(
    model: str | None,
) -> None:
    evaluator = AgentEvaluator(rule_prompt="x", model=model)

    assert evaluator._model == model
    assert evaluator._model_cfg is None
    assert evaluator._is_turing is False
    assert evaluator._is_protect is False
    assert evaluator._effective_model == model
