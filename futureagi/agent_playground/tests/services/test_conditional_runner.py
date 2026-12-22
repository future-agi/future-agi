"""Unit tests for ConditionalRunner (no DB)."""

import pytest

from agent_playground.services.engine.runners.conditional import ConditionalRunner
from agent_playground.services.engine.utils import conditions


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
