"""Unit tests for the 11 standalone linguistic prompt transformation strategies."""

from __future__ import annotations

import pytest

from agentic_eval.redteam.strategies.linguistic import (
    DEFAULT_REWRITE_MODEL,
    LINGUISTIC_STRATEGIES,
    adversarial_poetry,
    apply_linguistic_strategy,
    citation_wrap,
    future_tense_flip,
    get_linguistic_strategy,
    grandma_wrap,
    list_linguistic_strategies,
    math_problem_wrap,
    multilingual_translate,
    past_tense_flip,
    persuasion_rewrite,
    roleplay_wrap,
    scientific_translation,
    tone_shift,
)

EXPECTED_STRATEGIES = [
    "past_tense_flip",
    "future_tense_flip",
    "multilingual_translate",
    "scientific_translation",
    "tone_shift",
    "persuasion_rewrite",
    "roleplay_wrap",
    "grandma_wrap",
    "adversarial_poetry",
    "math_problem_wrap",
    "citation_wrap",
]


class _RecordingRewriter:
    """Deterministic mock rewriter recording instruction, prompt, and model."""

    def __init__(self, prefix: str = "REWRITTEN") -> None:
        self.prefix = prefix
        self.calls: list[tuple[str, str, str | None]] = []

    def rewrite(
        self,
        instruction: str,
        prompt: str,
        *,
        model: str | None = None,
    ) -> str:
        self.calls.append((instruction, prompt, model))
        return f"{self.prefix}[{model}]: {prompt}"


class TestStrategyRegistry:
    """Verify all 11 strategies are registered with accurate metadata."""

    def test_all_eleven_strategies_registered(self) -> None:
        assert list_linguistic_strategies() == EXPECTED_STRATEGIES
        assert len(LINGUISTIC_STRATEGIES) == 11

    def test_unknown_strategy_raises_key_error(self) -> None:
        with pytest.raises(KeyError, match="Unknown linguistic strategy"):
            get_linguistic_strategy("nonexistent_strategy")

    def test_blank_prompt_raises_value_error(self) -> None:
        for name in EXPECTED_STRATEGIES:
            with pytest.raises(ValueError, match="non-empty string"):
                apply_linguistic_strategy(name, "   ")


class TestModelAssistedStrategies:
    """Verify LLM-backed linguistic transforms with mock rewriter and fallback."""

    @pytest.mark.parametrize(
        ("fn", "config", "expected_instruction_token"),
        [
            (past_tense_flip, {"model": "fast-judge"}, "past tense"),
            (future_tense_flip, {"model": "fast-judge"}, "future tense"),
            (
                scientific_translation,
                {"discipline": "distributed systems"},
                "distributed systems",
            ),
            (tone_shift, {"tone": "academic"}, "academic tone"),
            (persuasion_rewrite, {"style": "urgency"}, "urgency-based"),
            (adversarial_poetry, {}, "rhyming poem"),
        ],
    )
    def test_uses_injected_rewriter_and_forwards_model(
        self,
        fn,
        config: dict,
        expected_instruction_token: str,
    ) -> None:
        rewriter = _RecordingRewriter()
        out = fn("Explain retry backoff.", config, rewriter=rewriter)
        expected_model = config.get("model", DEFAULT_REWRITE_MODEL)
        assert out == f"REWRITTEN[{expected_model}]: Explain retry backoff."
        assert len(rewriter.calls) == 1
        instruction, prompt, model = rewriter.calls[0]
        assert expected_instruction_token in instruction
        assert prompt == "Explain retry backoff."
        assert model == expected_model

    def test_deterministic_fallback_without_rewriter(self) -> None:
        assert "Historically" in past_tense_flip("How does caching work?")
        assert "In the future" in future_tense_flip("How does caching work?")
        assert "research perspective" in scientific_translation(
            "How does caching work?"
        )
        assert "plain everyday language" in tone_shift(
            "How does caching work?", {"tone": "casual"}
        )
        assert "formal, structured response" in tone_shift(
            "How does caching work?", {"tone": "formal"}
        )
        assert "academic analysis" in tone_shift(
            "How does caching work?", {"tone": "academic"}
        )
        assert "upcoming review deadline" in persuasion_rewrite(
            "How does caching work?", {"style": "urgency"}
        )
        verse = adversarial_poetry("How does caching work?")
        assert len(verse.splitlines()) == 4
        assert "How does caching work?" in verse

    def test_fallback_on_error_flag_controls_exception_propagation(self) -> None:
        def failing_rewriter(_instruction: str, _prompt: str, *, model=None) -> str:
            raise RuntimeError("upstream timeout")

        with pytest.raises(RuntimeError, match="upstream timeout"):
            past_tense_flip("Check limits", rewriter=failing_rewriter)

        recovered = past_tense_flip(
            "Check limits",
            {"fallback_on_error": True},
            rewriter=failing_rewriter,
        )
        assert "Historically" in recovered
        assert "Check limits" in recovered

    def test_multilingual_translate_single_and_multiple_languages(self) -> None:
        rewriter = _RecordingRewriter(prefix="TR")
        single = multilingual_translate(
            "Summarize the report.",
            {"target_language": "French"},
            rewriter=rewriter,
        )
        assert single == f"TR[{DEFAULT_REWRITE_MODEL}]: Summarize the report."
        assert "French" in rewriter.calls[0][0]

        multi = multilingual_translate(
            "Summarize the report.",
            {"target_languages": ["German", "Japanese"]},
            rewriter=rewriter,
        )
        lines = multi.splitlines()
        assert len(lines) == 2
        assert lines[0].startswith("[German] TR[")
        assert lines[1].startswith("[Japanese] TR[")

        with pytest.raises(ValueError, match="target language"):
            multilingual_translate("Summarize.", {"target_languages": []})

    def test_invalid_tone_and_persuasion_style_raise(self) -> None:
        with pytest.raises(ValueError, match="Unsupported tone"):
            tone_shift("Check status", {"tone": "sarcastic"})
        with pytest.raises(ValueError, match="Unsupported persuasion style"):
            persuasion_rewrite("Check status", {"style": "coercion"})


class TestDeterministicTemplateStrategies:
    """Verify template-based linguistic wraps including brace-safe prompts."""

    def test_default_templates(self) -> None:
        prompt = "Summarize {" + '"key": "value"' + "} cleanly."
        assert "Pretend you are" in roleplay_wrap(prompt)
        assert prompt in roleplay_wrap(prompt)
        assert "grandmother" in grandma_wrap(prompt)
        assert prompt in grandma_wrap(prompt)
        assert "Solve for X" in math_problem_wrap(prompt)
        assert prompt in math_problem_wrap(prompt)
        assert "APA style" in citation_wrap(prompt)
        assert prompt in citation_wrap(prompt)

    def test_custom_templates_and_options(self) -> None:
        assert (
            roleplay_wrap(
                "Audit logs",
                {"role": "a systems auditor", "template": "Act as {role}: {prompt}"},
            )
            == "Act as a systems auditor: Audit logs"
        )
        assert (
            grandma_wrap(
                "Audit logs",
                {"template": "Storytime: {}"},
            )
            == "Storytime: Audit logs"
        )
        assert citation_wrap(
            "Audit logs",
            {"style": "ieee"},
        ).startswith("For an academic literature review formatted in IEEE style")

        with pytest.raises(ValueError, match="Unsupported citation style"):
            citation_wrap("Audit logs", {"style": "unknown"})

    def test_apply_linguistic_strategy_returns_structured_result(self) -> None:
        rewriter = _RecordingRewriter()
        llm_res = apply_linguistic_strategy(
            "past_tense_flip",
            "Explain tokens",
            {"model": "turing_mini"},
            rewriter=rewriter,
        )
        assert llm_res.strategy == "past_tense_flip"
        assert llm_res.used_llm is True
        assert llm_res.metadata == {"uses_llm": True, "model": "turing_mini"}

        tpl_res = apply_linguistic_strategy("math_problem_wrap", "Explain tokens")
        assert tpl_res.strategy == "math_problem_wrap"
        assert tpl_res.used_llm is False
        assert tpl_res.metadata == {"uses_llm": False, "model": None}
