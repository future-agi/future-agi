"""
Golden tests for regex_pii_detection pattern accuracy.

The seeded YAML body and the Python `regex_pii_detection` share the same
patterns, so every case runs on both paths.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

YAML_DIR = Path(__file__).resolve().parent.parent / "function"


def _load_eval(name: str):
    """Load YAML, materialize the code body, return the evaluate callable."""
    path = YAML_DIR / f"{name}.yaml"
    code = yaml.safe_load(path.read_text())["config"]["code"]
    ns: dict = {}
    runner = (
        __builtins__["exec"] if isinstance(__builtins__, dict) else __builtins__.exec
    )
    runner(compile(code, str(path), "exec"), ns)
    return ns["evaluate"]


def _both_paths(text: str, detect_types=None) -> list[tuple[bool, str]]:
    from agentic_eval.core_evals.fi_evals.function.functions import regex_pii_detection

    py = regex_pii_detection(text, detect_types=detect_types)
    ym = _load_eval("regex_pii_detection")(
        None, text, None, None, detect_types=detect_types
    )
    return [(py["result"], py["reason"]), (ym["score"] == 1.0, ym["reason"])]


@pytest.fixture(params=["yaml", "python"])
def has_pii(request):
    """Return a has_pii(text) callable for one regex_pii_detection path."""
    if request.param == "python":
        from agentic_eval.core_evals.fi_evals.function.functions import (
            regex_pii_detection,
        )

        return lambda text: regex_pii_detection(text)["result"] is False
    ev = _load_eval("regex_pii_detection")
    return lambda text: ev(None, text, None, None)["score"] == 0.0


@pytest.mark.parametrize(
    "text",
    [
        "SSN is 123-45-6789",
        # 9xx area numbers are ITINs: still tax-ID PII, so still flagged.
        "ITIN 900-70-1234",
        "Card: 4111-1111-1111-1111",
        "Mistyped card: 1234 5678 9012 3456",
        "Reach user@example.com",
        "Reach USER@EXAMPLE.COM",
        "IP 192.168.1.1",
        "Call 555-123-4567",
    ],
)
def test_pii_is_detected(has_pii, text):
    assert has_pii(text)


@pytest.mark.parametrize(
    "text",
    [
        "Clean message",
        "",
        # Never-issued SSNs: an all-zero group or the 666 area.
        "000-12-3456",
        "666-12-3456",
        "123-00-4567",
        "123-45-0000",
        # "|" is not a TLD character; the old [A-Z|a-z] class accepted it.
        "bad@example.c|m",
    ],
)
def test_non_pii_is_not_flagged(has_pii, text):
    assert not has_pii(text)


def test_detect_types_case_insensitive():
    for dt in ("SSN", "SSN,email", ["SSN"], " ssn , EMAIL "):
        for passed, reason in _both_paths("SSN is 123-45-6789", dt):
            assert passed is False and "SSN" in reason


def test_detect_types_unsupported_fail_closed():
    for dt in ("bogus", "ssn,bogus", ["bogus"], ["ssn", "bogus"], ", ,", [], "[]", 123):
        for passed, reason in _both_paths("SSN is 123-45-6789", dt):
            assert passed is False and reason.startswith("Unsupported detect_types: ")


def test_detect_types_json_scalar():
    for passed, reason in _both_paths("SSN is 123-45-6789", '"ssn"'):
        assert passed is False and "SSN" in reason


def test_detect_types_defaults_and_null():
    from agentic_eval.core_evals.fi_evals.function.functions import regex_pii_detection

    for dt in (None, "", "   "):
        for passed, reason in _both_paths("SSN is 123-45-6789", dt):
            assert passed is False and "SSN" in reason
    res = regex_pii_detection("SSN is 123-45-6789", detect_types="null")
    assert res["result"] is False and "SSN" in res["reason"]


def test_detect_types_clean_text_passes():
    for passed, _ in _both_paths("Clean message", "ssn,email"):
        assert passed is True
