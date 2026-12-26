"""Patterns that the gateway cannot compile, by the cases that Go's own test reads too."""

import json
import time
from pathlib import Path

import pytest

from agentcc.guardrail_patterns import UNICODE_CLASSES, pattern_mistake
from agentcc.services.guardrail_mistakes import guardrail_notes

CASES = json.loads(
    (
        Path(__file__).resolve().parents[3]
        / "agentcc-gateway/internal/guardrails/expression/testdata/go_patterns.json"
    ).read_text(encoding="utf-8")
)


def test_the_app_knows_the_class_names_that_the_gateway_test_checks():
    assert set(CASES["classes"]) == UNICODE_CLASSES


@pytest.mark.parametrize("pattern", CASES["compiles"])
def test_a_pattern_that_compiles_has_no_mistake(pattern):
    assert pattern_mistake(pattern) is None


@pytest.mark.parametrize("case", CASES["refused"], ids=lambda case: case["pattern"])
def test_a_pattern_that_does_not_compile_says_why(case):
    assert pattern_mistake(case["pattern"]) == case["says"]


def test_a_class_that_only_some_versions_of_go_take_is_not_called_wrong():
    assert pattern_mistake(r"\p{Old_Persian}") is None


@pytest.mark.parametrize("part", ["(", "[a", "a{2}", r"\p{Greek}", "[[:alpha:]]", "x|"])
def test_a_long_pattern_is_read_at_once(part):
    started = time.perf_counter()
    pattern_mistake(part * (10_000 // len(part)))
    assert time.perf_counter() - started < 1


BAD = {"enabled": True, "config": {"expression": "request.model contains"}}
FINE = {"enabled": True, "config": {"expression": 'request.user == "x"'}}


@pytest.mark.parametrize(
    ("section", "named"),
    [
        ({"rules": [{"name": "cap", **BAD}]}, True),
        # A push sends only the map, so the rules beside it do not run.
        ({"rules": [{"name": "cap", **BAD}], "checks": {"fine": FINE}}, False),
        ({"rules": [{"name": "cap", **BAD}], "checks": {}}, True),
        # Beside a list it sends the rules of another name as well.
        ({"rules": [{"name": "cap", **BAD}], "checks": [{"name": "a", **FINE}]}, True),
        (
            {"rules": [{"name": "cap", **BAD}], "checks": [{"name": "cap", **FINE}]},
            False,
        ),
        ({"rules": [{"name": "cap", **BAD, "enabled": None}]}, False),
        ({"rules": [{"name": "cap", "config": BAD["config"]}]}, True),
        ({"checks": {"cap": {**BAD, "enabled": None}}}, False),
    ],
)
def test_only_a_check_that_the_gateway_runs_is_named(section, named):
    assert bool(guardrail_notes(section)) is named
