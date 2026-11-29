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
