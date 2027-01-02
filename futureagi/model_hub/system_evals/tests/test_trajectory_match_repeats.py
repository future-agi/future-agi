"""Check the catalog and Python trajectory scores against the same examples."""

import builtins
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from agentic_eval.core_evals.fi_evals.function.functions import trajectory_match

YAML_PATH = (
    Path(__file__).resolve().parent.parent / "function" / "trajectory_match.yaml"
)


@pytest.fixture(scope="module")
def catalog():
    code = yaml.safe_load(YAML_PATH.read_text())["config"]["code"]
    namespace: dict[str, Any] = {}
    builtins.exec(compile(code, str(YAML_PATH), "exec"), namespace)
    return namespace["evaluate"]


@pytest.mark.parametrize(
    ("mode", "actual", "expected", "score"),
    [
        # A missing repeat and an extra repeat in each mode.
        ("unordered", ["a"], ["a", "a"], 0.5),
        ("unordered", ["a", "a", "a"], ["a"], 1 / 3),
        ("subset", ["a"], ["a", "a"], 0.5),
        ("subset", ["a", "a", "a"], ["a"], 1.0),
        ("superset", ["a"], ["a", "a"], 1.0),
        ("superset", ["a", "a", "a"], ["a"], 1 / 3),
        ("strict", ["a"], ["a", "a"], 0.5),
        ("strict", ["a", "a", "a"], ["a"], 1 / 3),
        # Equal lengths and distinct names can hide different multiplicities.
        ("unordered", ["a", "a", "b"], ["a", "b", "b"], 0.5),
        ("subset", ["a", "a", "b"], ["a", "b", "b"], 2 / 3),
        ("superset", ["a", "a", "b"], ["a", "b", "b"], 2 / 3),
        ("unordered", ["a", "a", "b"], ["a", "b", "a"], 1.0),
        ("strict", ["a", "a", "b"], ["a", "b", "a"], 1 / 3),
        ("strict", ["a", "a"], ["a", "a"], 1.0),
        # Non-repeated, delimited and empty inputs keep their original scores.
        ("unordered", ["a", "b"], ["b", "c"], 1 / 3),
        ("subset", ["a", "b"], ["b", "c"], 0.5),
        ("superset", ["a", "b"], ["b", "c"], 0.5),
        ("strict", "a, b", ["a", "b"], 1.0),
        ("unordered", [], [], 1.0),
        ("unordered", [], ["a"], 0.0),
        ("subset", ["a"], [], 0.0),
        ("superset", [], ["a"], 1.0),
    ],
)
def test_trajectory_scores(catalog, mode, actual, expected, score):
    result = catalog(None, actual, expected, None, mode=mode)
    sdk = trajectory_match(actual, expected, mode=mode)
    assert result["score"] == pytest.approx(score)
    assert sdk["result"] == pytest.approx(score)


@pytest.mark.parametrize(
    ("mode", "score"),
    [("strict", 0.5), ("unordered", 0.5), ("subset", 1.0), ("superset", 0.5)],
)
def test_nested_arguments_do_not_change_action_identity(catalog, mode, score):
    actual = [
        {"name": "search", "args": {"filters": [{"tag": "one"}]}},
        {"action": "search", "args": {"filters": [{"tag": "two"}]}},
    ]
    expected = [{"name": "search", "args": {"filters": []}}]
    result = catalog(None, json.dumps(actual), expected, None, mode=mode)
    sdk = trajectory_match(actual, json.dumps(expected), mode=mode)
    assert result["score"] == pytest.approx(score)
    assert sdk["result"] == pytest.approx(score)


def test_structured_actions_use_stable_keys(catalog):
    call = {"action": {"name": "search", "args": {"ids": [1, 2]}}}
    reordered = {"action": {"args": {"ids": [1, 2]}, "name": "search"}}
    actual = [call, reordered]
    expected = [call, call]
    result = catalog(None, actual, expected, None, mode="unordered")
    sdk = trajectory_match(actual, expected, mode="unordered")
    assert result["score"] == sdk["result"] == 1.0
    assert "2/2" in result["reason"]
    assert "2/2" in sdk["reason"]


def test_structured_actions_are_distinct_from_json_strings(catalog):
    action = {"args": ["private"], "name": "search"}
    actual = [json.dumps(action, sort_keys=True)]
    expected = [{"action": action}]
    result = catalog(None, actual, expected, None, mode="subset")
    sdk = trajectory_match(actual, expected, mode="subset")
    assert result["score"] == sdk["result"] == 0.0
    assert "private" not in result["reason"]
    assert "private" not in sdk["reason"]


def _openai_call(call_id, name, arguments="{}"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


@pytest.mark.parametrize("mode", ["strict", "unordered", "subset", "superset"])
@pytest.mark.parametrize(
    ("actual", "expected", "score"),
    [
        # The id is new on every run, so it must not decide the match.
        ([_openai_call("call_1", "search")], [_openai_call("call_2", "search")], 1.0),
        ([_openai_call("call_1", "search")], ["search"], 1.0),
        ([_openai_call("call_1", "search")], [_openai_call("call_1", "book")], 0.0),
        # Only names are compared, so different arguments still match.
        (
            [_openai_call("call_1", "search", '{"q": "x"}')],
            [_openai_call("call_2", "search", '{"q": "y"}')],
            1.0,
        ),
        # A top-level name or action still wins.
        ([{"name": "search", "function": {"name": "book"}}], ["search"], 1.0),
        ([{"action": "search", "function": {"name": "book"}}], ["search"], 1.0),
        # Without a usable function name the whole item is compared, as before.
        ([{"function": {"name": ""}}], [str({"function": {"name": ""}})], 1.0),
        ([{"function": {"name": ["a"]}}], [str({"function": {"name": ["a"]}})], 1.0),
        ([{"function": {"name": 5}}], [str({"function": {"name": 5}})], 1.0),
        ([{"function": {}}], [str({"function": {}})], 1.0),
        ([{"function": "search"}], [str({"function": "search"})], 1.0),
        ([{"function": "search"}], ["search"], 0.0),
    ],
)
def test_openai_calls_match_by_function_name(catalog, mode, actual, expected, score):
    result = catalog(None, json.dumps(actual), json.dumps(expected), None, mode=mode)
    sdk = trajectory_match(actual, expected, mode=mode)
    assert result["score"] == sdk["result"] == score


@pytest.mark.parametrize(
    ("mode", "score"),
    [("strict", 0.5), ("unordered", 0.5), ("subset", 1.0), ("superset", 0.5)],
)
def test_repeated_openai_calls_are_counted(catalog, mode, score):
    actual = [_openai_call("call_1", "search"), _openai_call("call_2", "search")]
    expected = [_openai_call("call_3", "search")]
    result = catalog(None, json.dumps(actual), json.dumps(expected), None, mode=mode)
    sdk = trajectory_match(actual, expected, mode=mode)
    assert result["score"] == sdk["result"] == score
