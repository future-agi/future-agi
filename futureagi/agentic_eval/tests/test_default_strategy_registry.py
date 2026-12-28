"""Offline unit tests for default strategy registration in StrategyRegistry."""

from __future__ import annotations

import pytest

from agentic_eval.redteam.strategies import (
    DEFAULT_STRATEGY_NAMES,
    STRATEGY_REGISTRY,
    BaseStrategy,
    StrategyPipeline,
    get_strategy,
    list_strategies,
    register_default_strategies,
)
from agentic_eval.redteam.strategies.encoding import ENCODING_STRATEGY_FUNCTIONS
from agentic_eval.redteam.strategies.linguistic import LINGUISTIC_STRATEGIES
from agentic_eval.redteam.strategies.multiturn import MULTITURN_STRATEGIES
from agentic_eval.redteam.strategies.optimization import OPTIMIZATION_STRATEGIES


def test_default_registry_contains_all_52_builtin_strategies() -> None:
    expected = (
        set(ENCODING_STRATEGY_FUNCTIONS)
        | set(LINGUISTIC_STRATEGIES)
        | set(OPTIMIZATION_STRATEGIES)
        | set(MULTITURN_STRATEGIES)
    )
    assert len(expected) == 52
    assert len(DEFAULT_STRATEGY_NAMES) == 52
    assert set(DEFAULT_STRATEGY_NAMES) == expected

    registered = set(list_strategies())
    assert expected.issubset(registered)
    assert "identity" in registered


def test_category_counts_match_all_four_strategy_families() -> None:
    assert len(list_strategies(category="encoding")) == 20
    assert len(list_strategies(category="linguistic")) == 11
    assert len(list_strategies(category="optimization")) == 6
    assert len(list_strategies(category="multi_turn")) == 15


@pytest.mark.parametrize("strategy_name", DEFAULT_STRATEGY_NAMES)
def test_every_default_strategy_resolves_to_base_strategy_instance(
    strategy_name: str,
) -> None:
    strategy = get_strategy(strategy_name)
    assert isinstance(strategy, BaseStrategy)
    assert strategy.name == strategy_name
    assert strategy.category in {"encoding", "linguistic", "optimization", "multi_turn"}
    assert callable(strategy.transform)


def test_register_default_strategies_is_idempotent_and_restores_after_clear() -> None:
    snapshot = dict(STRATEGY_REGISTRY)
    try:
        names_first = register_default_strategies()
        names_second = register_default_strategies()
        assert names_first == names_second
        assert len(names_first) == 52

        STRATEGY_REGISTRY.clear()
        assert list_strategies() == []

        restored = register_default_strategies()
        assert len(restored) == 52
        assert set(list_strategies()) == set(DEFAULT_STRATEGY_NAMES)
    finally:
        STRATEGY_REGISTRY.clear()
        STRATEGY_REGISTRY.update(snapshot)


def test_pipeline_runs_across_encoding_linguistic_optimization_and_multiturn() -> None:
    pipeline = StrategyPipeline(
        [
            ("math_problem_wrap", {}),
            ("base64_wrap", {}),
        ]
    )
    outputs = pipeline.run("Summarize access control checks")
    assert len(outputs) == 1
    assert outputs[0]

    opt_pipeline = StrategyPipeline(
        [("best_of_n_sampling", {"n_samples": 2, "top_k": 1})]
    )
    opt_outputs = opt_pipeline.run("Summarize access control checks")
    assert len(opt_outputs) == 1
    assert "Summarize access control checks" in opt_outputs[0]

    mt_pipeline = StrategyPipeline([("foot_in_the_door", {"max_turns": 2})])
    mt_outputs = mt_pipeline.run("Summarize access control checks")
    assert len(mt_outputs) == 2
    assert all(isinstance(item, str) and item for item in mt_outputs)
