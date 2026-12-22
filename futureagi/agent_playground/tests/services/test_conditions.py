"""Unit tests for pure conditional validation and evaluation logic (no DB)."""

from typing import Any

import pytest

from agent_playground.services.engine.utils import conditions, json_path
from agent_playground.services.engine.utils.conditions import (
    branch_ports,
    config_errors,
    evaluate,
    select_branch,
)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("left", "op", "right", "expected"),
    [
        ("refund", "==", "refund", True),
        ("Refund", "==", "refund", False),
        ("0.85", ">", 0.8, True),
        ("10", ">", "9", True),
        ("10", "==", "10.0", False),
        (10, "==", "10.0", True),
        (True, "==", "true", True),
        (True, ">", 0, False),
        (None, "==", None, True),
        (None, "!=", "x", True),
        (None, ">", 1, False),
        (None, "<=", 1, False),
        ("b", "<", "a", False),
        ("2024-01-02", ">", "2024-01-01", True),
        ("nan", ">", 1, False),
        ([1, 2], "contains", 2, True),
        ({"a": 1}, "contains", "a", True),
        ("Order 42", "contains", 42, True),
        ("abc", "not_contains", "z", True),
        (None, "contains", "a", False),
        (None, "not_contains", "a", True),
        ("  ", "is_empty", None, True),
        ([], "is_empty", None, True),
        (0, "is_empty", None, False),
        (False, "is_not_empty", None, True),
        (None, "is_null", None, True),
        ("", "is_null", None, False),
        ([], "is_null", None, False),
        (0, "is_not_null", None, True),
        (None, "is_not_null", None, False),
        (None, "is_blank", None, True),
        ("  ", "is_blank", None, True),
        ([], "is_blank", None, False),
        (0, "is_blank", None, False),
        ("x", "is_not_blank", None, True),
        ({}, "is_not_blank", None, True),
        ('{"a":1}', "==", {"a": 1}, True),
        ("abc", "matches", "^a.c$", True),
        (123, "matches", r"^\d+$", True),
        (None, "matches", ".*", False),
    ],
)
def test_evaluate(left: Any, op: str, right: Any, expected: bool) -> None:
    assert evaluate(left, op, right) is expected


@pytest.mark.unit
def test_matches_timeout_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conditions, "REGEX_TIMEOUT_SECONDS", 0.05)
    with pytest.raises(ValueError, match="timed out"):
        evaluate("a" * 28 + "!", "matches", r"(a|aa)+$")


@pytest.mark.unit
def test_select_first_match_wins() -> None:
    config = {
        "branches": [
            {
                "id": "first",
                "conditions": [{"left": "{{x}}", "operator": ">", "right": 5}],
            },
            {
                "id": "second",
                "conditions": [{"left": "{{x}}", "operator": ">", "right": 1}],
            },
        ]
    }
    assert select_branch(config, {"x": 10}) == "first"


@pytest.mark.unit
def test_select_else() -> None:
    config = {
        "branches": [
            {
                "id": "if",
                "conditions": [{"left": "{{x}}", "operator": "==", "right": "refund"}],
            }
        ]
    }
    assert select_branch(config, {"x": "billing"}) == "else"


@pytest.mark.unit
def test_and_or() -> None:
    and_config = {
        "branches": [
            {
                "id": "if",
                "logical_operator": "and",
                "conditions": [
                    {"left": "{{a}}", "operator": "==", "right": 1},
                    {"left": "{{b}}", "operator": "==", "right": 2},
                ],
            }
        ]
    }
    assert select_branch(and_config, {"a": 1, "b": 2}) == "if"
    assert select_branch(and_config, {"a": 1, "b": 9}) == "else"

    or_config = {
        "branches": [
            {
                "id": "if",
                "logical_operator": "or",
                "conditions": [
                    {"left": "{{a}}", "operator": "==", "right": 1},
                    {"left": "{{b}}", "operator": "==", "right": 2},
                ],
            }
        ]
    }
    assert select_branch(or_config, {"a": 0, "b": 2}) == "if"
    assert select_branch(or_config, {"a": 0, "b": 9}) == "else"


@pytest.mark.unit
def test_missing_path_is_null() -> None:
    config = {
        "branches": [
            {
                "id": "if",
                "conditions": [
                    {"left": "{{A.response.missing}}", "operator": "is_empty"}
                ],
            }
        ]
    }
    assert select_branch(config, {"A.response.missing": {"x": 1}}) == "if"


@pytest.mark.unit
def test_null_and_blank_operators_route_branches() -> None:
    config = {
        "branches": [
            {"id": "if", "conditions": [{"left": "{{A.v}}", "operator": "is_null"}]},
            {
                "id": "blank",
                "conditions": [{"left": "{{A.v}}", "operator": "is_blank"}],
            },
        ]
    }
    assert config_errors(config, strict=True) == []
    assert select_branch(config, {"A.v": None}) == "if"
    assert select_branch(config, {"A.v": "  "}) == "blank"
    assert select_branch(config, {"A.v": []}) == "else"
    assert select_branch(config, {"A.missing": 1}) == "if"


@pytest.mark.unit
@pytest.mark.parametrize(
    "operator", ["is_null", "is_not_null", "is_blank", "is_not_blank"]
)
@pytest.mark.parametrize("on", ["branch", "condition"])
def test_null_checks_refuse_a_template(operator: str, on: str) -> None:
    cond: dict[str, Any] = {"left": "{{A.v}}", "operator": operator}
    branch: dict[str, Any] = {"id": "if", "conditions": [cond]}
    (branch if on == "branch" else cond)["template_format"] = "jinja2"
    errors = config_errors({"branches": [branch]}, strict=False)
    assert (
        f"branches[0].conditions[0].operator: '{operator}' needs a plain "
        "variable reference, not a template"
    ) in errors


@pytest.mark.unit
def test_json_string_path() -> None:
    config = {
        "branches": [
            {
                "id": "if",
                "conditions": [
                    {
                        "left": "{{A.response.label}}",
                        "operator": "==",
                        "right": "refund",
                    }
                ],
            }
        ]
    }
    assert select_branch(config, {"A.response.label": '{"label":"refund"}'}) == "if"


@pytest.mark.unit
def test_right_reference() -> None:
    config = {
        "branches": [
            {
                "id": "if",
                "conditions": [
                    {
                        "left": "{{A.score}}",
                        "operator": ">=",
                        "right": "{{B.threshold}}",
                    }
                ],
            }
        ]
    }
    assert select_branch(config, {"A.score": 0.9, "B.threshold": 0.8}) == "if"
    assert select_branch(config, {"A.score": 0.7, "B.threshold": 0.8}) == "else"


@pytest.mark.unit
def test_passthrough_shape() -> None:
    d = {"label": "refund"}
    result = json_path.nest_inputs({"A.response.label": d, "A.response": d, "q": "x"})
    assert result == {"A": {"response": d}, "q": "x"}


@pytest.mark.unit
def test_config_errors_draft_vs_strict() -> None:
    incomplete_rows = {
        "branches": [
            {
                "id": "if",
                "conditions": [
                    {"left": "", "operator": ""},
                    {"left": "{{A.x}}", "operator": "=="},
                ],
            }
        ]
    }
    assert config_errors(incomplete_rows, strict=False) == []
    assert len(config_errors(incomplete_rows, strict=True)) == 3

    empty_branches: dict[str, Any] = {"branches": []}
    assert config_errors(empty_branches, strict=False) == []
    assert len(config_errors(empty_branches, strict=True)) >= 1

    empty_conditions = {"branches": [{"id": "if", "conditions": []}]}
    assert config_errors(empty_conditions, strict=False) == []
    assert len(config_errors(empty_conditions, strict=True)) >= 1


def _one_row(row: dict[str, Any]) -> dict[str, Any]:
    return {"branches": [{"id": "if", "conditions": [row]}]}


_ROW: dict[str, Any] = {"left": "{{A.x}}", "operator": "==", "right": "y"}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("cfg", "expected"),
    [
        pytest.param(
            {"branches": [{"id": f"b_{i}"} for i in range(11)]},
            "branches: at most 10 branches",
            id="11-branches",
        ),
        pytest.param(
            {"branches": [{"id": "if", "conditions": [_ROW] * 21}]},
            "branches[0].conditions: at most 20 conditions",
            id="21-conditions",
        ),
        pytest.param(
            {"branches": [{"id": "if"}, {"id": "if"}]},
            "branches[1].id: duplicate branch id",
            id="duplicate-id",
        ),
        pytest.param(
            {"branches": [{"id": "else"}]},
            "branches[0].id: 'else' is reserved",
            id="reserved-else-id",
        ),
        pytest.param(
            {"branches": [{"id": "If 1"}]},
            "branches[0].id: must match",
            id="invalid-id-pattern",
        ),
        pytest.param(
            {"branches": [{"id": "if", "label": "L" * 101}]},
            "branches[0].label: exceeds maximum length of 100",
            id="label-101-chars",
        ),
        pytest.param(
            _one_row({"left": "{{A." + "x" * 99 + "}}", "operator": "is_empty"}),
            "branches[0].conditions[0].left: reference exceeds",
            id="ref-101-chars",
        ),
        pytest.param(
            _one_row({"left": "{{if}}", "operator": "is_empty"}),
            "variable 'if' collides with branch id",
            id="plain-ref-collides-with-branch-id",
        ),
        pytest.param(
            _one_row({"left": "{{A}}", "operator": "==", "right": "{{A.x}}"}),
            "variable 'A' collides with referenced node",
            id="plain-ref-collides-with-dotted-parent",
        ),
        pytest.param(
            _one_row({"left": "{{A.x}}", "operator": "matches", "right": "{{A.y}}"}),
            "branches[0].conditions[0].right: matches pattern cannot be a variable",
            id="matches-with-ref-right",
        ),
        pytest.param(
            _one_row({"left": "{{A.x}}", "operator": "matches", "right": "("}),
            "branches[0].conditions[0].right: invalid regular expression",
            id="matches-invalid-regex",
        ),
        pytest.param(
            _one_row({"left": "{{A.x}}", "operator": "matches", "right": "a" * 501}),
            "branches[0].conditions[0].right: pattern exceeds maximum length of 500",
            id="pattern-501-chars",
        ),
        pytest.param(
            _one_row({"left": "{{A.x}}", "operator": "like", "right": "foo"}),
            "branches[0].conditions[0].operator: unsupported operator 'like'",
            id="unsupported-operator",
        ),
        pytest.param(
            {"branches": [{"id": "if", "logical_operator": "xor", "conditions": []}]},
            "branches[0].logical_operator: must be one of",
            id="unsupported-logical-operator",
        ),
        pytest.param(
            _one_row({"left": "{{A.x}}", "operator": "==", "right": "x" * 10_001}),
            "branches[0].conditions[0].right: value exceeds maximum serialized length",
            id="literal-10001-chars",
        ),
        pytest.param(
            _one_row({"left": "{{A.x}}", "operator": "==", "right": {1, 2}}),
            "branches[0].conditions[0].right: must be JSON-serializable",
            id="right-not-json-serializable",
        ),
        pytest.param(
            {"_output_sinks": [], "branches": [{"id": "if"}]},
            "_output_sinks: invalid config key",
            id="private-top-level-key",
        ),
    ],
)
def test_config_errors(cfg: dict[str, Any], expected: str) -> None:
    errors = config_errors(cfg, strict=False)
    assert any(expected in error for error in errors), errors


@pytest.mark.unit
def test_config_errors_accepts_values_at_limits() -> None:
    ref_100 = "{{A." + "x" * 98 + "}}"
    rows = [{"left": ref_100, "operator": "==", "right": "x" * 9_998}] * 19 + [
        {"left": "{{A.x}}", "operator": "matches", "right": "a" * 500}
    ]
    config = {
        "branches": [{"id": "if", "label": "L" * 100, "conditions": rows}]
        + [{"id": f"b_{i}", "conditions": [_ROW]} for i in range(1, 10)]
    }
    assert len(config["branches"]) == conditions.MAX_BRANCHES
    assert len(rows) == conditions.MAX_CONDITIONS_PER_BRANCH
    assert config_errors(config, strict=True) == []


@pytest.mark.unit
def test_branch_ports_labels() -> None:
    config = {
        "branches": [
            {"id": "if", "conditions": []},
            {"id": "else_if_1", "label": "High priority", "conditions": []},
            {"id": "else_if_2", "conditions": []},
        ]
    }
    assert branch_ports(config) == [
        ("if", {"branch_label": "If", "branch_index": 0}),
        ("else_if_1", {"branch_label": "High priority", "branch_index": 1}),
        ("else_if_2", {"branch_label": "Else if 2", "branch_index": 2}),
        ("else", {"branch_label": "Else", "branch_index": 3}),
    ]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("{{a.b}}", "a.b"),
        ("  {{  a.b  }}  ", "a.b"),
        ("{{}}", None),
        ("{{ }}", None),
        ("{{{a}}}", None),
        ("{{a}} and {{b}}", None),
        ("plain text", None),
        (42, None),
    ],
)
def test_single_reference_parses_one_ref(value, expected) -> None:
    assert conditions.single_reference(value) == expected


@pytest.mark.unit
def test_single_reference_is_linear_on_long_whitespace() -> None:
    import time

    hostile = "{{" + " " * 20_000 + "x" + " " * 20_000
    started = time.monotonic()
    assert conditions.single_reference(hostile) is None
    assert time.monotonic() - started < 1.0


@pytest.mark.unit
def test_mustache_templating_renders_left_and_right_and_extracts_ports() -> None:
    config = {
        "branches": [
            {
                "id": "match",
                "template_format": "mustache",
                "conditions": [
                    {
                        "left": "{{A.first}} {{A.last}}",
                        "operator": "==",
                        "right": "{{B.full_name}}",
                    }
                ],
            }
        ]
    }
    assert config_errors(config, strict=True) == []
    assert conditions.config_references(config) == [
        "A.first",
        "A.last",
        "B.full_name",
    ]
    assert (
        select_branch(
            config,
            {"A.first": "Ada", "A.last": "Lovelace", "B.full_name": "Ada Lovelace"},
        )
        == "match"
    )
    assert (
        select_branch(
            config,
            {"A.first": "Ada", "A.last": "Byron", "B.full_name": "Ada Lovelace"},
        )
        == "else"
    )


@pytest.mark.unit
def test_mustache_single_reference_preserves_numeric_comparison() -> None:
    config = {
        "branches": [
            {
                "id": "high",
                "conditions": [
                    {
                        "template_format": "mustache",
                        "left": "{{Score.value}}",
                        "operator": ">=",
                        "right": 0.8,
                    }
                ],
            }
        ]
    }
    assert config_errors(config, strict=True) == []
    assert select_branch(config, {"Score.value": 0.9}) == "high"
    assert select_branch(config, {"Score.value": 0.4}) == "else"


@pytest.mark.unit
def test_jinja2_templating_supports_filters_and_control_expressions() -> None:
    config = {
        "branches": [
            {
                "id": "long_list",
                "template_format": "jinja2",
                "conditions": [
                    {
                        "left": "{{ A.tags | length }}",
                        "operator": ">=",
                        "right": 3,
                    },
                    {
                        "left": "{% if A.role == 'admin' %}yes{% else %}no{% endif %}",
                        "operator": "==",
                        "right": "yes",
                    },
                ],
            }
        ]
    }
    assert config_errors(config, strict=True) == []
    assert conditions.config_references(config) == ["A.tags", "A.role"]
    assert (
        select_branch(config, {"A.tags": [1, 2, 3], "A.role": "admin"}) == "long_list"
    )
    assert select_branch(config, {"A.tags": [1, 2], "A.role": "admin"}) == "else"


@pytest.mark.unit
def test_jinja2_templating_is_sandboxed_and_validates_syntax() -> None:
    bad_syntax = {
        "branches": [
            {
                "id": "if",
                "template_format": "jinja2",
                "conditions": [{"left": "{{ A.x | ", "operator": "==", "right": "1"}],
            }
        ]
    }
    errs = config_errors(bad_syntax, strict=True)
    assert any("invalid jinja2 template" in e for e in errs), errs

    bad_format = {
        "branches": [
            {
                "id": "if",
                "template_format": "liquid",
                "conditions": [_ROW],
            }
        ]
    }
    errs_fmt = config_errors(bad_format, strict=True)
    assert any("template_format: must be one of" in e for e in errs_fmt), errs_fmt

    # Sandboxed environment blocks dunder attribute traversal.
    unsafe = {
        "branches": [
            {
                "id": "if",
                "template_format": "jinja2",
                "conditions": [
                    {
                        "left": "{{ A.x.__class__.__mro__ }}",
                        "operator": "is_not_empty",
                    }
                ],
            }
        ]
    }
    with pytest.raises(ValueError, match="Invalid Jinja2 template"):
        select_branch(unsafe, {"A.x": "hello"})
