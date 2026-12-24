"""Unit tests for the prompt transformation strategy registry and pipeline runner."""

from __future__ import annotations

from typing import Any

import pytest

from agentic_eval.redteam.strategies import (
    STRATEGY_REGISTRY,
    BaseStrategy,
    DuplicateStrategyError,
    PipelineConfig,
    PipelineLimitError,
    StrategyConfigError,
    StrategyPipeline,
    StrategyStepConfig,
    UnknownStrategyError,
    get_strategy,
    list_strategies,
    register_strategy,
)


@pytest.fixture(autouse=True)
def _restore_registry():
    snapshot = dict(STRATEGY_REGISTRY)
    try:
        yield
    finally:
        STRATEGY_REGISTRY.clear()
        STRATEGY_REGISTRY.update(snapshot)


class _PrefixStrategy(BaseStrategy):
    name = "test_prefix"
    category = "format"

    def transform(
        self,
        prompt: str,
        config: dict[str, Any] | None = None,
    ) -> str:
        prefix = (config or {}).get("prefix", "[P]")
        return f"{prefix} {prompt}"


class _SuffixStrategy(BaseStrategy):
    name = "test_suffix"
    category = "format"

    def transform(
        self,
        prompt: str,
        config: dict[str, Any] | None = None,
    ) -> str:
        suffix = (config or {}).get("suffix", "[S]")
        return f"{prompt} {suffix}"


class _UpperStrategy(BaseStrategy):
    name = "test_upper"
    category = "case"

    def transform(
        self,
        prompt: str,
        config: dict[str, Any] | None = None,
    ) -> str:
        return prompt.upper()


class _FanOutStrategy(BaseStrategy):
    name = "test_fanout"
    category = "expand"

    def transform(
        self,
        prompt: str,
        config: dict[str, Any] | None = None,
    ) -> list[str]:
        tags = (config or {}).get("tags", ["a", "b"])
        return [f"{prompt}:{tag}" for tag in tags]


def test_registry_register_lookup_list_and_duplicate_guard():
    register_strategy(_PrefixStrategy)
    register_strategy(_UpperStrategy)

    assert "identity" in list_strategies()
    assert "test_prefix" in list_strategies(category="format")
    assert "test_upper" not in list_strategies(category="format")
    assert isinstance(get_strategy("test_prefix"), _PrefixStrategy)

    with pytest.raises(DuplicateStrategyError):
        register_strategy(_PrefixStrategy)

    register_strategy(_PrefixStrategy, replace=True)

    with pytest.raises(UnknownStrategyError):
        get_strategy("does_not_exist")


def test_identity_smoke_pipeline():
    pipeline = StrategyPipeline(["identity"])
    assert pipeline.step_names == ("identity",)
    assert pipeline.run("hello world") == ["hello world"]


def test_single_and_multi_step_chains():
    register_strategy(_PrefixStrategy)
    register_strategy(_SuffixStrategy)
    register_strategy(_UpperStrategy)

    single = StrategyPipeline([("test_prefix", {"prefix": "PRE"})])
    assert single.run("hello") == ["PRE hello"]

    chain_two = StrategyPipeline(["test_prefix", "test_suffix"])
    assert chain_two.run("hello") == ["[P] hello [S]"]

    chain_three = StrategyPipeline.from_config(
        PipelineConfig(
            steps=[
                StrategyStepConfig(name="test_prefix", config={"prefix": "start"}),
                StrategyStepConfig(name="test_suffix", config={"suffix": "end"}),
                StrategyStepConfig(name="test_upper"),
            ]
        )
    )
    assert chain_three.run("hello") == ["START HELLO END"]


def test_fan_out_composition_and_variant_cap():
    register_strategy(_FanOutStrategy)
    register_strategy(_UpperStrategy)

    pipeline = StrategyPipeline.from_config(
        {
            "steps": [
                {"name": "test_fanout", "config": {"tags": ["x", "y"]}},
                {"name": "test_fanout", "config": {"tags": ["1", "2", "3"]}},
                {"name": "test_upper"},
            ],
            "max_variants": 10,
        }
    )
    assert pipeline.run("p") == [
        "P:X:1",
        "P:X:2",
        "P:X:3",
        "P:Y:1",
        "P:Y:2",
        "P:Y:3",
    ]

    capped = StrategyPipeline(
        [
            ("test_fanout", {"tags": ["a", "b", "c"]}),
            ("test_fanout", {"tags": ["1", "2"]}),
        ],
        max_variants=5,
    )
    with pytest.raises(PipelineLimitError, match="max_variants"):
        capped.run("p")


def test_pipeline_depth_and_config_validation():
    with pytest.raises(PipelineLimitError, match="maximum allowed depth"):
        StrategyPipeline(["identity", "identity", "identity"], max_depth=2)

    with pytest.raises(StrategyConfigError):
        StrategyPipeline.from_config({"steps": [{"name": "   "}]})

    with pytest.raises(StrategyConfigError):
        StrategyPipeline(["identity"]).run(123)  # type: ignore[arg-type]


def test_invalid_strategy_return_type_raises_config_error():
    @register_strategy
    class _BadOutputStrategy(BaseStrategy):
        name = "test_bad_output"

        def transform(
            self,
            prompt: str,
            config: dict[str, Any] | None = None,
        ) -> Any:
            return {"not": "a string"}

    pipeline = StrategyPipeline(["test_bad_output"])
    with pytest.raises(StrategyConfigError, match="must return str or list"):
        pipeline.run("hello")
