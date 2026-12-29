"""Tests for ASR text normalization and CJK-aware tokenization (#3320)."""

from __future__ import annotations

import builtins
from functools import cache
from pathlib import Path

import pytest
import yaml
from django.conf import settings

from agentic_eval.core_evals.fi_evals.function.functions import (
    calculate_character_error_rate,
    calculate_match_error_rate,
    calculate_word_error_rate,
    calculate_word_info_lost,
    calculate_word_info_preserved,
    custom_code_eval,
)
from agentic_eval.core_evals.fi_utils import sandbox
from model_hub.management.commands.seed_system_evals import (
    SYSTEM_EVALS_VERSION,
    load_yaml_evals,
)

FUNCTION_DIR = Path(__file__).resolve().parent.parent / "function"

ASR_EVALS = (
    ("word_error_rate", calculate_word_error_rate, "word"),
    ("character_error_rate", calculate_character_error_rate, "char"),
    ("match_error_rate", calculate_match_error_rate, "word"),
    ("word_info_lost", calculate_word_info_lost, "word"),
    ("word_info_preserved", calculate_word_info_preserved, "word"),
)


@cache
def _load_eval(name: str):
    """Load one YAML body the same way the system-eval tests do."""
    path = FUNCTION_DIR / f"{name}.yaml"
    code = yaml.safe_load(path.read_text())["config"]["code"]
    namespace: dict = {}
    builtins.exec(compile(code, str(path), "exec"), namespace)
    return namespace["evaluate"]


def _yaml_score(
    name: str,
    reference: str,
    hypothesis: str,
    **kwargs,
) -> float:
    return _load_eval(name)(None, hypothesis, reference, None, **kwargs)["score"]


# Issue #3320 table-driven normalization + CJK tokenization expectations.
NORMALIZED_TABLE = [
    ("Hello, world!", "hello world", 1.0, 1.0),
    ("It's 100% fine.", "its 100 fine", 1.0, 1.0),
    ("今日はいい天気ですね。", "今日は いい天気ですね", 1.0, 1.0),
    ("今天天气很好！", "今天天气很好", 1.0, 1.0),
    ("電話は０３－１２３４", "電話は03-1234", 1.0, 1.0),
    ("今日はいい天気ですね", "今日はいい元気ですね", 0.9, 0.9),
    ("book a table for two", "book a cable for two", 0.8, 1 - 1 / 16),
    ("人々が来た", "人が来た", 0.8, 0.8),
    ("ｱｲｳ", "ｴｵ", 0.0, 0.0),
    ("〇", "", 0.0, 0.0),
    ("ﾃｽﾄです", "テストです", 1.0, 1.0),
]


@pytest.mark.parametrize(
    ("reference", "hypothesis", "expected_wer_score", "expected_cer_score"),
    NORMALIZED_TABLE,
)
def test_wer_and_cer_normalized_table(
    reference: str,
    hypothesis: str,
    expected_wer_score: float,
    expected_cer_score: float,
):
    """WER (tokenize=auto) and CER (tokenize=char) match issue #3320 table."""
    assert _yaml_score(
        "word_error_rate",
        reference,
        hypothesis,
        normalize=True,
        tokenize="auto",
    ) == pytest.approx(expected_wer_score)
    assert calculate_word_error_rate(
        reference,
        hypothesis,
        normalize=True,
        tokenize="auto",
    )["result"] == pytest.approx(expected_wer_score)

    assert _yaml_score(
        "character_error_rate",
        reference,
        hypothesis,
        normalize=True,
        tokenize="char",
    ) == pytest.approx(expected_cer_score)
    assert calculate_character_error_rate(
        reference,
        hypothesis,
        normalize=True,
        tokenize="char",
    )["result"] == pytest.approx(expected_cer_score)


@pytest.mark.parametrize(
    ("reference", "hypothesis"),
    [
        ("Hello, world!", "hello world"),
        ("今日はいい天気ですね。", "今日は いい天気ですね"),
        ("今天天气很好！", "今天天气很好"),
        ("電話は０３－１２３４", "電話は03-1234"),
    ],
)
@pytest.mark.parametrize(
    ("name", "sdk_fn", "_default_tok"),
    ASR_EVALS,
)
def test_all_five_asr_evals_score_perfect_on_formatting_diffs(
    name: str,
    sdk_fn,
    _default_tok: str,
    reference: str,
    hypothesis: str,
):
    """Formatting-only diffs score 1.0 across all 5 ASR evals when normalized."""
    assert _yaml_score(
        name,
        reference,
        hypothesis,
        normalize=True,
        tokenize="auto",
    ) == pytest.approx(1.0)
    assert sdk_fn(
        reference,
        hypothesis,
        normalize=True,
        tokenize="auto",
    )["result"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("name", "sdk_fn", "_default_tok"),
    ASR_EVALS,
)
def test_yaml_and_sdk_agree_on_single_cjk_substitution(
    name: str,
    sdk_fn,
    _default_tok: str,
):
    """YAML and SDK copies stay aligned on CJK substitutions with tokenize=auto."""
    reference = "今日はいい天気ですね"
    hypothesis = "今日はいい元気ですね"
    yaml_score = _yaml_score(
        name,
        reference,
        hypothesis,
        normalize=True,
        tokenize="auto",
    )
    sdk_score = sdk_fn(
        reference,
        hypothesis,
        normalize=True,
        tokenize="auto",
    )["result"]
    assert yaml_score == pytest.approx(sdk_score)
    assert 0.0 < yaml_score < 1.0


def test_legacy_defaults_remain_unchanged():
    """Default normalize=False and default tokenize preserve legacy behavior."""
    # Unspaced Japanese with one-char difference is a single word under word split.
    assert _yaml_score(
        "word_error_rate",
        "今日はいい天気ですね",
        "今日はいい元気ですね",
    ) == pytest.approx(0.0)
    assert calculate_word_error_rate(
        "今日はいい天気ですね",
        "今日はいい元気ですね",
    )["result"] == pytest.approx(0.0)

    # Punctuation still counts as a word difference when normalize=False.
    assert _yaml_score(
        "word_error_rate",
        "Hello, world!",
        "hello world",
    ) == pytest.approx(0.0)
    assert calculate_word_error_rate(
        "Hello, world!",
        "hello world",
    )["result"] == pytest.approx(0.0)

    # CER default counts punctuation and spaces when normalize=False.
    cer_yaml = _yaml_score("character_error_rate", "Hello, world!", "hello world")
    cer_sdk = calculate_character_error_rate("Hello, world!", "hello world")["result"]
    assert cer_yaml == pytest.approx(cer_sdk)
    assert cer_yaml < 1.0


def test_mixed_script_auto_tokenization():
    """Auto mode splits CJK per character while keeping Latin/digit runs whole."""
    reference = "私はPython 3.12を使います。"
    hypothesis = "私は python 3 12 を 使います"
    assert _yaml_score(
        "word_error_rate",
        reference,
        hypothesis,
        normalize=True,
        tokenize="auto",
    ) == pytest.approx(1.0)
    assert calculate_word_error_rate(
        reference,
        hypothesis,
        normalize=True,
        tokenize="auto",
    )["result"] == pytest.approx(1.0)


@pytest.mark.parametrize(("name", "sdk_fn", "_default_tok"), ASR_EVALS)
def test_invalid_normalize_and_tokenize_raise_value_error(
    name: str,
    sdk_fn,
    _default_tok: str,
):
    with pytest.raises(ValueError, match="normalize"):
        _yaml_score(name, "a", "a", normalize="yes")
    with pytest.raises(ValueError, match="normalize"):
        sdk_fn("a", "a", normalize="yes")

    with pytest.raises(ValueError, match="tokenize"):
        _yaml_score(name, "a", "a", tokenize="sentence")
    with pytest.raises(ValueError, match="tokenize"):
        sdk_fn("a", "a", tokenize="sentence")


def test_yaml_bodies_run_through_local_sandbox_with_normalization(monkeypatch):
    """Exercise all 5 YAML bodies in the local sandbox with normalize/tokenize."""
    monkeypatch.setattr(sandbox, "_call_executor_service", lambda *args, **kwargs: None)
    monkeypatch.setattr(settings, "CODE_EXECUTOR_LOCAL_FALLBACK", True)
    from agentic_eval.core_evals.fi_utils.tests._local_sandbox_harness import (
        patch_local_executor,
    )

    patch_local_executor(monkeypatch)
    monkeypatch.setattr(settings, "CLOUD_DEPLOYMENT", "")

    for name, _sdk_fn, _default_tok in ASR_EVALS:
        path = FUNCTION_DIR / f"{name}.yaml"
        code = yaml.safe_load(path.read_text())["config"]["code"]
        result = custom_code_eval(
            code,
            reference="今日はいい天気ですね。",
            hypothesis="今日は いい天気ですね",
            normalize=True,
            tokenize="auto",
        )
        assert result["result"] == pytest.approx(1.0)


def test_seeder_exposes_asr_normalization_config_and_bumped_version():
    assert SYSTEM_EVALS_VERSION >= 52
    evals = {definition["name"]: definition for definition in load_yaml_evals()}

    for name, _sdk_fn, default_tok in ASR_EVALS:
        definition = evals[name]
        inner_config = definition["config"]["config"]
        assert inner_config["normalize"] == {"type": "boolean", "default": False}
        assert inner_config["tokenize"] == {"type": "option", "default": default_tok}
        params_option = definition["config"]["config_params_option"]
        assert params_option["tokenize"] == ["word", "char", "auto"]
        params_desc = definition["config"]["config_params_desc"]
        assert "normalize" in params_desc
        assert "tokenize" in params_desc


def test_merge_code_eval_kwargs_forwards_binding_config_and_defaults():
    from types import SimpleNamespace

    from model_hub.utils.function_eval_params import merge_code_eval_kwargs

    evals = {definition["name"]: definition for definition in load_yaml_evals()}
    wer_template = SimpleNamespace(
        eval_type="code", config=evals["word_error_rate"]["config"]
    )

    merged = merge_code_eval_kwargs(
        {},
        wer_template,
        {"config": {"normalize": True, "tokenize": "auto"}},
    )
    assert merged == {"normalize": True, "tokenize": "auto"}
    assert _yaml_score(
        "word_error_rate", "Hello, world!", "hello world", **merged
    ) == pytest.approx(1.0)

    # Empty strings from form submissions fall back to defaults cleanly.
    merged_empty = merge_code_eval_kwargs(
        {},
        wer_template,
        {"config": {"normalize": "", "tokenize": ""}},
    )
    assert _yaml_score(
        "word_error_rate", "Hello, world!", "hello world", **merged_empty
    ) == pytest.approx(0.0)
    assert calculate_word_error_rate("Hello, world!", "hello world", **merged_empty)[
        "result"
    ] == pytest.approx(0.0)


def test_mer_preserves_cjk_iteration_mark_errors():
    assert _yaml_score(
        "match_error_rate",
        "人々が来た",
        "人が来た",
        normalize=True,
        tokenize="auto",
    ) == pytest.approx(0.8)
    assert calculate_match_error_rate(
        "人々が来た",
        "人が来た",
        normalize=True,
        tokenize="auto",
    )["result"] == pytest.approx(0.8)
