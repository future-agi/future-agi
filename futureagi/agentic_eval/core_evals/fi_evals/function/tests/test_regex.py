"""Unit tests for bounded match time and re.search parity in functions.regex()."""

import re
import time

import pytest

from agentic_eval.core_evals.fi_evals.function.functions import (
    RegexMatchTimeoutError,
    regex,
)


@pytest.mark.parametrize(
    ("pattern", "text"),
    [
        (r"hello", "say hello world"),
        (r"hello", "say goodbye"),
        (r"^foo\d+$", "foo123"),
        (r"^foo\d+$", "bar foo123"),
        (r"(?i)order\s+#([0-9]+)", "Your ORDER  #42 is ready"),
        (r"(?m)^line2$", "line1\nline2\nline3"),
        (r"(?<=\$)\d+\.\d{2}", "Total: $19.99"),
        (r"([a-z]+)-\1", "abc-abc"),
        (r"([a-z]+)-\1", "abc-def"),
        (r"\b[A-Z]{2,}\b", "no caps here"),
    ],
)
def test_regex_matches_std_re_search_parity(pattern, text):
    expected = re.search(pattern, text) is not None
    actual = regex(pattern, text)
    assert actual["result"] is expected
    if expected:
        assert actual["reason"] == f"regex pattern {pattern} found in output"
    else:
        assert actual["reason"] == f"regex pattern {pattern} not found in output"


def test_regex_catastrophic_backtracking_stops_within_limit():
    # Classic catastrophic backtracking: (a+)+b against many 'a's + '!'
    pattern = r"(a+)+b"
    text = "a" * 32 + "!"
    limit = 0.25

    started = time.monotonic()
    with pytest.raises(RegexMatchTimeoutError, match=r"0\.25s"):
        regex(pattern, text, timeout_seconds=limit)
    elapsed = time.monotonic() - started
    # Spawn + kill + join overhead stays well below the unbounded multi-minute hang.
    assert elapsed < 5.0


def test_regex_respects_env_timeout_limit(monkeypatch):
    monkeypatch.setenv("FI_EVAL_REGEX_TIMEOUT_SECONDS", "0.2")
    with pytest.raises(RegexMatchTimeoutError, match=r"0\.2s"):
        regex(r"(a+)+b", "a" * 32 + "!")


def test_regex_invalid_pattern_raises_re_error():
    with pytest.raises(re.error):
        regex(r"[unclosed", "text")


@pytest.mark.parametrize("bad_limit", [0, -1, float("nan"), float("inf")])
def test_regex_rejects_non_positive_or_non_finite_timeout(bad_limit):
    with pytest.raises(ValueError, match="timeout_seconds"):
        regex(r"abc", "abc", timeout_seconds=bad_limit)
