"""The Regex function bounds the time spent on one match.

Pattern syntax and the found / not-found results are unchanged; a match that
runs past the limit is reported as an evaluation error.
"""

import re
import time

import pytest

from agentic_eval.core_evals.fi_evals.function import functions
from agentic_eval.core_evals.fi_evals.function.function_evaluator import (
    FunctionEvaluator,
)


def _raise_timeout(*args, **kwargs):
    raise TimeoutError("regex timed out")


@pytest.mark.unit
def test_match_is_called_with_time_limit(monkeypatch):
    real_search = functions._bounded_re.search
    calls = []

    def spy(pattern, string, *args, **kwargs):
        calls.append(kwargs)
        return real_search(pattern, string, *args, **kwargs)

    monkeypatch.setattr(functions._bounded_re, "search", spy)

    assert functions.regex("b+", "abbbc")["result"] is True
    assert calls == [{"timeout": functions.REGEX_MATCH_TIMEOUT_SECONDS}]


@pytest.mark.unit
def test_time_limit_is_finite_and_positive():
    assert 0 < functions.REGEX_MATCH_TIMEOUT_SECONDS <= 10


@pytest.mark.unit
def test_timeout_becomes_value_error(monkeypatch):
    monkeypatch.setattr(functions._bounded_re, "search", _raise_timeout)

    with pytest.raises(ValueError, match="exceeded the time limit"):
        functions.regex("a", "a")


@pytest.mark.unit
@pytest.mark.parametrize(
    "pattern,text",
    [
        (r"(a+)+$", "a" * 5000 + "!"),
        (r"(a|aa)+$", "a" * 5000 + "!"),
        (r"(a*)*b", "a" * 5000),
        (r"(\w+\s?)+$", "word " * 1000 + "!"),
    ],
)
def test_backtracking_shapes_finish_within_bound(monkeypatch, pattern, text):
    monkeypatch.setattr(functions, "REGEX_MATCH_TIMEOUT_SECONDS", 0.05)

    started = time.monotonic()
    try:
        out = functions.regex(pattern, text)
    except ValueError as err:
        assert "exceeded the time limit" in str(err)
    else:
        assert out["result"] in (True, False)
    assert time.monotonic() - started < 3.0

    # The worker is free again: an ordinary match still succeeds.
    assert functions.regex("abc", "xxabcxx")["result"] is True


@pytest.mark.unit
def test_invalid_pattern_still_raises_re_error():
    with pytest.raises(re.error):
        functions.regex("(", "text")


@pytest.mark.unit
def test_found_and_not_found_reasons_unchanged():
    assert functions.regex(r"\d+", "order 42") == {
        "result": True,
        "reason": "regex pattern \\d+ found in output",
    }
    assert functions.regex(r"\d+", "no digits") == {
        "result": False,
        "reason": "regex pattern \\d+ not found in output",
    }


@pytest.mark.unit
def test_regex_operation_is_registered():
    assert functions.operations["Regex"] is functions.regex


@pytest.mark.unit
def test_function_evaluator_surfaces_timeout_as_value_error(monkeypatch):
    monkeypatch.setattr(functions._bounded_re, "search", _raise_timeout)
    evaluator = FunctionEvaluator(
        function_name="Regex", function_arguments={"pattern": "a+"}
    )

    with pytest.raises(ValueError, match="exceeded the time limit"):
        evaluator._evaluate(text="aaa")


@pytest.mark.unit
def test_function_evaluator_wraps_invalid_pattern():
    evaluator = FunctionEvaluator(
        function_name="Regex", function_arguments={"pattern": "("}
    )

    with pytest.raises(ValueError, match="Evaluation failed for 'Regex'"):
        evaluator._evaluate(text="aaa")


@pytest.mark.unit
def test_function_evaluator_match_result():
    evaluator = FunctionEvaluator(
        function_name="Regex", function_arguments={"pattern": "a+"}
    )

    result = evaluator._evaluate(text="xaay")

    assert result["metrics"][0]["value"] == 1.0
    assert result["reason"] == "regex pattern a+ found in output"


# Pattern / subject pairs whose result on the match engine (after brace
# escaping) must equal the standard engine's result: literal braces, braces in
# character classes, escaped braces, repeat counts and forms the match engine
# reads differently when left unescaped (fuzzy constraints, spaced counts).
_BRACE_PARITY_CASES = [
    # Literal "{" forms.
    ("a{", "xa{y"),
    ("a{", "aaa"),
    ("{x}", "say {x} now"),
    ("{x}", "x"),
    ("x{,", "x{,"),
    ("x{,", "xx"),
    ("{1,2", "{1,2"),
    ("{1,2", "12"),
    ("x{1,2", "x{1,2"),
    ("x{1,2", "xx"),
    (r"\d{a}", "7{a}"),
    (r"\d{a}", "77"),
    ("{}", "{}"),
    ("a{}", "a{}"),
    ("a{}", "a"),
    ("{a,b}", "{a,b}"),
    ("a{1,b}", "a{1,b}"),
    ("a{-1}", "a{-1}"),
    ("a{ }", "a{ }"),
    ("{", "{"),
    ("}{", "}{"),
    ("a}", "a}"),
    ("{{", "a{{b"),
    ("a{٢}", "a{٢}"),
    ("a{٢}", "aa"),
    ("x{1, 2}", "x{1, 2}"),
    ("x{1, 2}", "xx"),
    # Forms the match engine reads as fuzzy constraints when unescaped.
    ("{e}", "{e}"),
    ("{e}", "abc"),
    ("a{e}", "a{e}"),
    ("a{e<=1}", "a{e<=1}"),
    ("a{e<=1}", "b"),
    ("(a){e<=1}", "a{e<=1}"),
    ("(?:abc){i<=1}", "abxc"),
    ("(?:abc){i<=1}", "abc{i<=1}"),
    # Verbose mode: a spaced count is literal text for the standard engine.
    ("(?x)a{ 2}", "aaa"),
    ("(?x)a{ 2}", "a{2}"),
    ("(?x)a{2 }", "a{2}"),
    ("(?x)a{2 }", "aa"),
    # Braces inside character classes.
    ("[{]", "a{b"),
    ("[{]", "ab"),
    ("[^{]+", "{{ab{"),
    ("[{}]{2}", "x{}y"),
    ("[]{]", "a{"),
    ("[]{]", "a]"),
    ("[^]{]", "]{x"),
    (r"[\]{]{2}", "a]{b"),
    (r"[\]{]{2}", "a{b"),
    # Escaped braces.
    (r"\{", "a{b"),
    (r"\{2\}", "a{2}"),
    (r"\{2\}", "aa"),
    (r"\\{2}", "\\\\"),
    (r"\\{x}", "\\{x}"),
    # Named characters keep their braces.
    (r"\N{EM DASH}", "a—b"),
    (r"\N{EM DASH}", "N{EM DASH}"),
    (r"x\N{DIGIT TWO}{2}", "x22"),
    (r"x\N{DIGIT TWO}{2}", "x2"),
    (r"\N{LEFT CURLY BRACKET}{x}", "{{x}"),
    (r"[\N{LEFT CURLY BRACKET}]", "a{b"),
    # Repeat counts.
    ("a{2}", "aaa"),
    ("a{2}", "a"),
    ("a{2,}", "baaaa"),
    ("a{2,}", "ba"),
    ("a{,3}", "aaaaa"),
    ("a{,3}b", "aaaab"),
    ("a{2,3}", "aaaa"),
    ("a{2,3}", "a"),
    ("a{0}", "a"),
    ("a{,}b", "aaab"),
    ("(?:ab){2}", "xababab"),
    ("a{2}?", "aaa"),
    ("a{2,}+", "aaaa"),
    ("b{1,}c", "abbbc"),
    ("café{2}", "caféé"),
    # Counts and literal braces together.
    ("a{2}{x}", "aa{x}"),
    ("a{2}{x}", "aa"),
    (r"\d{2,}{", "123{"),
    (r"\d{2,}{", "123"),
]


def _search_result(match):
    return (match is not None, match.group(0) if match else None)


@pytest.mark.unit
def test_brace_parity_case_count():
    assert len(_BRACE_PARITY_CASES) >= 40


@pytest.mark.unit
@pytest.mark.parametrize("pattern,text", _BRACE_PARITY_CASES)
def test_escaped_pattern_matches_like_standard_engine(pattern, text):
    expected = _search_result(re.search(pattern, text))

    escaped = functions._escape_literal_braces(pattern)
    actual = _search_result(
        functions._bounded_re.search(
            escaped, text, timeout=functions.REGEX_MATCH_TIMEOUT_SECONDS
        )
    )

    assert actual == expected
    assert functions.regex(pattern, text)["result"] is expected[0]


@pytest.mark.unit
@pytest.mark.parametrize(
    "pattern,escaped",
    [
        ("a{", "a\\{"),
        ("{x}", "\\{x}"),
        ("a{e<=1}", "a\\{e<=1}"),
        ("a{2}", "a{2}"),
        ("a{2,}", "a{2,}"),
        ("a{,3}", "a{,3}"),
        ("a{2,3}", "a{2,3}"),
        ("a{,}", "a{,}"),
        ("[{]", "[{]"),
        ("[]{]{2}", "[]{]{2}"),
        ("[^]{]", "[^]{]"),
        (r"\{x}", r"\{x}"),
        (r"\\{2}", r"\\{2}"),
        (r"\N{EM DASH}{x}", r"\N{EM DASH}\{x}"),
        (r"\N{DIGIT TWO}{2}", r"\N{DIGIT TWO}{2}"),
        ("no braces", "no braces"),
    ],
)
def test_escape_literal_braces_output(pattern, escaped):
    assert functions._escape_literal_braces(pattern) == escaped


@pytest.mark.unit
def test_match_receives_escaped_pattern_and_reason_keeps_original(monkeypatch):
    real_search = functions._bounded_re.search
    seen = []

    def spy(pattern, string, *args, **kwargs):
        seen.append(pattern)
        return real_search(pattern, string, *args, **kwargs)

    monkeypatch.setattr(functions._bounded_re, "search", spy)

    out = functions.regex("a{e<=1}", "a{e<=1}")

    assert seen == ["a\\{e<=1}"]
    assert out == {"result": True, "reason": "regex pattern a{e<=1} found in output"}
