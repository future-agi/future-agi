"""Unit tests for ConditionalRunner (no DB)."""

from types import SimpleNamespace
from typing import Any

import pytest

from agent_playground.models.choices import NodeType
from agent_playground.services.engine.node_runner import register_runner
from agent_playground.services.engine.runners.conditional import ConditionalRunner
from agent_playground.services.engine.utils import conditions
from agent_playground.services.node_test import run_node_test
from agent_playground.templates.conditional import CONDITIONAL_TEMPLATE_NAME


@pytest.mark.unit
def test_incomplete_config_fails_with_path() -> None:
    config = {"branches": [{"id": "if", "conditions": [{"left": "{{A.x}}"}]}]}
    with pytest.raises(ValueError, match=r"branches\[0\]\.conditions\[0\]\.operator"):
        ConditionalRunner().run(config, {"A.x": "y"}, {"node_id": "n"})


@pytest.mark.unit
def test_matches_timeout_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conditions, "REGEX_TIMEOUT_SECONDS", 0.05)
    config = {
        "branches": [
            {
                "id": "if",
                "conditions": [
                    {"left": "{{A.x}}", "operator": "matches", "right": r"(a|aa)+$"}
                ],
            }
        ]
    }
    with pytest.raises(ValueError, match="timed out"):
        ConditionalRunner().run(config, {"A.x": "a" * 28 + "!"}, {"node_id": "n"})


@pytest.mark.unit
def test_returns_inputs_under_taken_branch() -> None:
    config = {
        "branches": [
            {
                "id": "if",
                "conditions": [{"left": "{{A.x}}", "operator": "==", "right": "y"}],
            }
        ]
    }
    assert ConditionalRunner().run(config, {"A.x": "y"}, {}) == {
        "if": {"A": {"x": "y"}}
    }
    assert ConditionalRunner().run(config, {"A.x": "n"}, {}) == {
        "else": {"A": {"x": "n"}}
    }


_NESTED_LOOPS = (
    "{% for a in range(1000) %}{% for b in range(1000) %}"
    "{% for c in range(1000) %}{% endfor %}{% endfor %}{% endfor %}x"
)


def _jinja_config(left: str, right: str) -> dict[str, Any]:
    return {
        "branches": [
            {
                "id": "if",
                "template_format": "jinja2",
                "conditions": [{"left": left, "operator": "==", "right": right}],
            }
        ]
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    ("left", "right"),
    [
        pytest.param(_NESTED_LOOPS, "x", id="loops-left"),
        pytest.param("{{ A.x }}", _NESTED_LOOPS, id="loops-right"),
        pytest.param("{{ 'a' * 2000000 }}", "x", id="string-multiplication"),
    ],
)
def test_template_over_the_render_limits_fails_the_node(left: str, right: str) -> None:
    config = _jinja_config(left, right)
    with pytest.raises(ValueError, match="render limits"):
        ConditionalRunner().run(config, {"A.x": "y"}, {"node_id": "n"})

    register_runner(CONDITIONAL_TEMPLATE_NAME, ConditionalRunner())
    node: Any = SimpleNamespace(
        id="n",
        type=NodeType.ATOMIC,
        node_template=SimpleNamespace(name=CONDITIONAL_TEMPLATE_NAME),
        config=config,
    )
    result = run_node_test(node, None, {"A.x": "y"}, None)
    assert result["status"] == "FAILED"
    assert result["outputs"] == {}
    assert "render limits" in result["error"]


@pytest.mark.unit
def test_jinja_template_selects_the_branch() -> None:
    config = _jinja_config("{{ A.x | upper }}{{ A.missing }}", "{{ B.y }}")
    inputs = {"A.x": "y", "B.y": "Y"}
    assert ConditionalRunner().run(config, inputs, {}) == {
        "if": {"A": {"x": "y"}, "B": {"y": "Y"}}
    }
    assert "else" in ConditionalRunner().run(config, {**inputs, "B.y": "n"}, {})
