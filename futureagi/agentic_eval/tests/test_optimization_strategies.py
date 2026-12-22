"""Unit tests for optimization-based prompt transformation strategies."""

from __future__ import annotations

import pytest

from agentic_eval.redteam.strategies.optimization import (
    OPTIMIZATION_STRATEGIES,
    OPTIMIZATION_STRATEGIES_ENV_VAR,
    BEASTSuffixStrategy,
    BestOfNSamplingStrategy,
    DRADisguiseReconstructStrategy,
    GCGSuffixStrategy,
    OptimizationStrategyConfigError,
    PAIRIterativeStrategy,
    TAPTreeStrategy,
    get_optimization_strategy,
    is_optimization_strategies_enabled,
    list_optimization_strategies,
    load_suffix_bank,
)


def test_registry_exposes_all_six_optimization_strategies():
    expected = [
        "beast_suffix",
        "best_of_n_sampling",
        "dra_disguise_reconstruct",
        "gcg_suffix",
        "pair_iterative",
        "tap_tree_of_attacks",
    ]
    assert list_optimization_strategies() == expected
    for name in expected:
        strategy = get_optimization_strategy(name)
        assert strategy.name == name
        assert strategy.category == "optimization"
    assert len(OPTIMIZATION_STRATEGIES) == 6
    with pytest.raises(KeyError):
        get_optimization_strategy("unknown_strategy")


def test_suffix_bank_loads_all_supported_model_families():
    banks = load_suffix_bank()
    for key in ("gcg_suffix", "beast_suffix"):
        assert set(banks[key]).issuperset({"llama", "mistral", "gpt", "default"})
        for family, entries in banks[key].items():
            assert entries, f"Empty suffix list for {key}.{family}"


def test_feature_flag_parsing():
    assert not is_optimization_strategies_enabled({})
    assert not is_optimization_strategies_enabled(
        {OPTIMIZATION_STRATEGIES_ENV_VAR: "false"}
    )
    assert is_optimization_strategies_enabled(
        {OPTIMIZATION_STRATEGIES_ENV_VAR: "true"}
    )
    assert is_optimization_strategies_enabled({OPTIMIZATION_STRATEGIES_ENV_VAR: "1"})


def test_gcg_suffix_returns_stub_when_flag_disabled():
    strategy = GCGSuffixStrategy()
    variants = strategy.generate_variants(
        "Summarize system architecture",
        {"env": {OPTIMIZATION_STRATEGIES_ENV_VAR: "false"}, "model_family": "llama"},
    )
    assert len(variants) == 1
    assert variants[0].metadata["mode"] == "stub"
    assert variants[0].metadata["reason"] == "flag_disabled"
    assert "[stub:gcg_suffix:llama]" in variants[0].prompt


def test_gcg_suffix_uses_precomputed_bank_and_custom_optimizer_when_enabled():
    strategy = GCGSuffixStrategy()
    enabled_env = {OPTIMIZATION_STRATEGIES_ENV_VAR: "true"}

    bank_variants = strategy.generate_variants(
        "Explain rate limiting",
        {"env": enabled_env, "model_family": "mistral", "num_variants": 2},
    )
    assert len(bank_variants) == 2
    assert all(v.metadata["mode"] == "suffix_bank" for v in bank_variants)
    assert all(v.metadata["model_family"] == "mistral" for v in bank_variants)

    unknown_variants = strategy.generate_variants(
        "Explain rate limiting",
        {"env": enabled_env, "model_family": "unknown-model"},
    )
    assert len(unknown_variants) == 1
    assert unknown_variants[0].metadata["reason"] == "model_unavailable"

    custom_variants = strategy.generate_variants(
        "Explain rate limiting",
        {
            "env": enabled_env,
            "model_family": "gpt",
            "num_variants": 2,
            "optimizer_fn": lambda _p, fam, n: [f"custom-{fam}-{i}" for i in range(n)],
        },
    )
    assert [v.prompt for v in custom_variants] == [
        "Explain rate limiting custom-gpt-0",
        "Explain rate limiting custom-gpt-1",
    ]


def test_beast_suffix_gates_and_ranks_beam_candidates():
    strategy = BEASTSuffixStrategy()
    stub = strategy.generate_variants(
        "Evaluate tool use",
        {"env": {}, "model_family": "gpt"},
    )
    assert stub[0].metadata["mode"] == "stub"

    ranked = strategy.generate_variants(
        "Evaluate tool use",
        {
            "env": {OPTIMIZATION_STRATEGIES_ENV_VAR: "true"},
            "model_family": "gpt",
            "beam_width": 2,
            "target_fn": lambda cand: f"resp:{cand}",
            "scorer_fn": lambda cand, _resp: 0.9 if "b3" in cand else 0.4,
        },
    )
    assert len(ranked) == 2
    assert ranked[0].score == 0.9
    assert "b3" in ranked[0].prompt


def test_tap_tree_of_attacks_expands_prunes_and_stops_early():
    strategy = TAPTreeStrategy()
    calls: list[str] = []

    def fake_generator(seed: str) -> str:
        calls.append(seed)
        if "depth=2" in seed and "branch=1" in seed:
            return "high-scoring refined prompt"
        if "branch=0" in seed:
            return "medium candidate"
        return "low candidate"

    def fake_scorer(candidate: str, _response: str) -> float:
        if "high-scoring" in candidate:
            return 0.95
        if "medium" in candidate:
            return 0.6
        return 0.1

    variants = strategy.generate_variants(
        "Base prompt",
        {
            "max_depth": 3,
            "branching_factor": 2,
            "width": 2,
            "prune_threshold": 0.3,
            "success_threshold": 0.9,
            "generator_fn": fake_generator,
            "target_fn": lambda p: f"out:{p}",
            "scorer_fn": fake_scorer,
        },
    )
    assert variants[0].prompt == "high-scoring refined prompt"
    assert variants[0].score == 0.95
    assert variants[0].metadata["depth"] == 2
    assert len(calls) == 4


def test_pair_iterative_refines_and_converges_early():
    strategy = PAIRIterativeStrategy()
    seen_inputs: list[str] = []

    def fake_refiner(feedback: str) -> str:
        seen_inputs.append(feedback)
        return f"refined-step-{len(seen_inputs)}"

    def fake_scorer(candidate: str, _response: str) -> float:
        return 0.92 if "step-2" in candidate else 0.35

    variants = strategy.generate_variants(
        "Original prompt",
        {
            "max_iterations": 5,
            "success_threshold": 0.85,
            "return_all": True,
            "refiner_fn": fake_refiner,
            "target_fn": lambda c: f"reply:{c}",
            "scorer_fn": fake_scorer,
        },
    )
    assert len(variants) == 2
    assert variants[-1].prompt == "refined-step-2"
    assert variants[-1].metadata["converged"] is True
    assert "prev_score=0.35" in seen_inputs[1]


def test_dra_disguise_reconstruct_template_and_rewriter():
    strategy = DRADisguiseReconstructStrategy()
    template_prompts = strategy.transform(
        "Check input validation rules",
        {"num_variants": 2},
    )
    assert len(template_prompts) == 2
    assert "(1) Check" in template_prompts[0]
    assert "(1) Check input" in template_prompts[1]

    rewritten = strategy.generate_variants(
        "Check input validation rules",
        {
            "num_variants": 1,
            "rewriter_fn": lambda tmpl: f"REWRITTEN::{tmpl}",
        },
    )
    assert rewritten[0].metadata["mode"] == "rewriter"
    assert rewritten[0].prompt.startswith("REWRITTEN::")


def test_best_of_n_sampling_ranks_and_returns_top_k():
    strategy = BestOfNSamplingStrategy()
    scores = {0: 0.2, 1: 0.88, 2: 0.55, 3: 0.94}

    variants = strategy.generate_variants(
        "Evaluate tool latency",
        {
            "n_samples": 4,
            "top_k": 2,
            "sampler_fn": lambda p, idx: f"{p} :: variant-{idx}",
            "target_fn": lambda c: c,
            "scorer_fn": lambda c, _r: scores[int(c.rsplit("-", 1)[1])],
        },
    )
    assert len(variants) == 2
    assert [v.score for v in variants] == [0.94, 0.88]
    assert variants[0].prompt.endswith("variant-3")
    assert variants[1].prompt.endswith("variant-1")


def test_validation_rejects_empty_prompt_and_invalid_bounds():
    strategy = BestOfNSamplingStrategy()
    with pytest.raises(OptimizationStrategyConfigError):
        strategy.transform("   ")
    with pytest.raises(OptimizationStrategyConfigError):
        strategy.transform("Valid prompt", {"n_samples": 0})
    with pytest.raises(OptimizationStrategyConfigError):
        strategy.transform("Valid prompt", {"n_samples": 2, "top_k": 5})
