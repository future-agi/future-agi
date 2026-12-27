"""trajectory_match must count repeated actions in its order-free modes."""

import builtins
from pathlib import Path

import pytest
import yaml

from agentic_eval.core_evals.fi_evals.function.functions import trajectory_match

YAML_PATH = (
    Path(__file__).resolve().parent.parent / "function" / "trajectory_match.yaml"
)

CASES = [
    ("unordered", ["a"], ["a", "a"], 0.5),
    ("unordered", ["a", "a", "a"], ["a"], 1 / 3),
    ("unordered", ["b", "a", "a"], ["a", "a", "b"], 1.0),
    ("subset", ["a"], ["a", "a"], 0.5),
    ("subset", ["a", "a", "a"], ["a"], 1.0),
    ("superset", ["a", "a", "a"], ["a"], 1 / 3),
    ("superset", ["a"], ["a", "a"], 1.0),
    ("superset", [], ["a"], 1.0),
]


def _catalog_score(actual, expected, mode):
    code = yaml.safe_load(YAML_PATH.read_text())["config"]["code"]
    namespace: dict = {}
    builtins.exec(compile(code, "trajectory_match", "exec"), namespace)
    return namespace["evaluate"](None, actual, expected, None, mode=mode)["score"]


@pytest.mark.parametrize("mode,actual,expected,score", CASES)
def test_catalog_code(mode, actual, expected, score):
    assert _catalog_score(actual, expected, mode) == pytest.approx(score)


@pytest.mark.parametrize("mode,actual,expected,score", CASES)
def test_sdk_function(mode, actual, expected, score):
    result = trajectory_match(actual, expected, mode=mode)["result"]
    assert result == pytest.approx(score)
