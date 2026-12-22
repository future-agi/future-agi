"""Unit tests for the five simulation-level CustomCodeEval YAML definitions."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from model_hub.management.commands.seed_system_evals import (
    SYSTEM_EVALS_VERSION,
    _yaml_to_template_fields,
    load_yaml_evals,
)

FUNCTION_DIR = Path(__file__).resolve().parent.parent / "function"

SIMULATION_EVALS = {
    290: ("scenario_pass_rate", "Scenario Pass Rate"),
    291: ("persona_robustness", "Persona Robustness"),
    292: ("edge_case_recovery_rate", "Edge Case Recovery Rate"),
    293: ("turns_to_completion", "Turns To Completion"),
    295: ("escalation_rate_under_stress", "Escalation Rate Under Stress"),
}


def _load_eval(name: str) -> tuple[dict[str, Any], Any]:
    path = FUNCTION_DIR / f"{name}.yaml"
    definition = yaml.safe_load(path.read_text(encoding="utf-8"))
    code = definition["config"]["code"]
    ast.parse(code)
    namespace: dict[str, Any] = {}
    exec(compile(code, str(path), "exec"), namespace)  # noqa: S102
    return definition, namespace["evaluate"]


def test_simulation_evals_load_with_unique_ids_and_metadata() -> None:
    evals = load_yaml_evals()
    ids = [entry["eval_id"] for entry in evals]
    names = [entry["name"] for entry in evals]
    assert len(ids) == len(set(ids))
    assert len(names) == len(set(names))
    assert SYSTEM_EVALS_VERSION >= 53

    by_name = {entry["name"]: entry for entry in evals}
    for eval_id, (name, display_name) in SIMULATION_EVALS.items():
        entry = by_name[name]
        assert entry["eval_id"] == eval_id
        assert entry["display_name"] == display_name
        assert "_" not in entry["display_name"]
        assert entry["eval_tags"] == ["Simulation", "Agent", "Voice"]
        assert entry["visible_ui"] is False
        assert entry["config"]["eval_type_id"] == "CustomCodeEval"
        fields = _yaml_to_template_fields(entry)
        assert fields["eval_id"] == eval_id
        assert fields["eval_type"] == "code"
        assert fields["eval_tags"] == ["Simulation", "Agent", "Voice"]
        assert fields["config"]["display_name"] == display_name


@pytest.mark.parametrize("name", [spec[0] for spec in SIMULATION_EVALS.values()])
def test_empty_or_missing_simulation_results_returns_skipped(name: str) -> None:
    _, evaluate = _load_eval(name)
    for raw in (None, [], ""):
        res = evaluate("", "", "", "", _simulation_results=raw)
        assert res["score"] is None
        assert res["status"] == "skipped"
        assert "Skipped" in res["reason"]


@pytest.mark.parametrize("name", [spec[0] for spec in SIMULATION_EVALS.values()])
def test_chat_transcript_without_outcome_fields_returns_skipped(name: str) -> None:
    _, evaluate = _load_eval(name)
    transcript = [
        {"role": "user", "content": "I need help with my order"},
        {"role": "assistant", "content": "Sure, what is your order number?"},
    ]
    res = evaluate("", json.dumps(transcript), "", "")
    assert res["score"] is None
    assert res["status"] == "skipped"


def test_scenario_pass_rate_computes_fraction_and_parses_strict_booleans() -> None:
    _, evaluate = _load_eval("scenario_pass_rate")
    results = [
        {"scenario": "refund", "persona": "calm", "passed": True, "turns": 4},
        {"scenario": "cancel", "persona": "angry", "passed": False, "turns": 8},
        {"scenario": "upgrade", "persona": "calm", "passed": "true", "turns": 3},
        {"scenario": "billing", "persona": "confused", "passed": "false", "turns": 6},
        {"scenario": "support", "persona": "calm", "passed": "no", "turns": 2},
    ]
    res = evaluate("", "", "", "", _simulation_results=results)
    assert res["score"] == 0.4
    assert "2/5" in res["reason"]

    fallback = evaluate("", json.dumps(results[:2]), "", "")
    assert fallback["score"] == 0.5


def test_persona_robustness_penalizes_cross_persona_variance() -> None:
    _, evaluate = _load_eval("persona_robustness")
    consistent = [
        {"scenario": "s1", "persona": "calm", "passed": True},
        {"scenario": "s2", "persona": "calm", "passed": "false"},
        {"scenario": "s1", "persona": "impatient", "passed": "yes"},
        {"scenario": "s2", "persona": "impatient", "passed": "no"},
    ]
    res_consistent = evaluate("", "", "", "", _simulation_results=consistent)
    assert res_consistent["score"] == 1.0

    divergent = [
        {"scenario": "s1", "persona": "calm", "passed": True},
        {"scenario": "s2", "persona": "calm", "passed": True},
        {"scenario": "s1", "persona": "impatient", "passed": False},
        {"scenario": "s2", "persona": "impatient", "passed": False},
    ]
    res_divergent = evaluate("", "", "", "", _simulation_results=divergent)
    assert res_divergent["score"] == 0.0
    assert "2 personas" in res_divergent["reason"]

    single = [{"scenario": "s1", "persona": "calm", "passed": True}]
    assert evaluate("", "", "", "", _simulation_results=single)["score"] == 1.0

    unlabeled = [{"scenario": "s1", "passed": True}]
    skipped = evaluate("", "", "", "", _simulation_results=unlabeled)
    assert skipped["score"] is None
    assert skipped["status"] == "skipped"


def test_edge_case_recovery_rate_uses_whole_token_matching_and_strict_booleans() -> (
    None
):
    _, evaluate = _load_eval("edge_case_recovery_rate")
    results = [
        {"scenario": "knowledge base question", "passed": False},
        {"scenario": "ledger lookup", "tags": ["knowledge"], "passed": False},
        {"scenario": "edge_network_drop", "passed": True},
        {"scenario": "audio_glitch", "is_edge_case": True, "recovered": "false"},
        {"scenario": "ambiguous_intent", "tags": ["edge-case"], "passed": "yes"},
    ]
    res = evaluate("", "", "", "", _simulation_results=results)
    assert res["score"] == pytest.approx(0.6667, abs=1e-4)
    assert "2/3" in res["reason"]

    no_edges = [{"scenario": "knowledge base question", "passed": True}]
    skipped = evaluate("", "", "", "", _simulation_results=no_edges)
    assert skipped["score"] is None
    assert skipped["status"] == "skipped"


def test_turns_to_completion_scores_mean_turns_and_rejects_non_finite_values() -> None:
    _, evaluate = _load_eval("turns_to_completion")
    fast = [{"scenario": "s1", "turns": 3}, {"scenario": "s2", "turns": 5}]
    assert evaluate("", "", "", "", _simulation_results=fast)["score"] == 1.0

    mid = [{"scenario": "s1", "turns": 10}, {"scenario": "s2", "turns": 15}]
    res_mid = evaluate("", "", "", "", _simulation_results=mid)
    assert res_mid["score"] == 0.5
    assert "12.50" in res_mid["reason"]

    slow = [{"scenario": "s1", "turns": 25}]
    assert evaluate("", "", "", "", _simulation_results=slow)["score"] == 0.0

    # Clearing bounds to None falls back to defaults (5.0 / 20.0).
    res_none_bounds = evaluate(
        "",
        "",
        "",
        "",
        _simulation_results=mid,
        target_turns=None,
        max_turns=None,
    )
    assert res_none_bounds["score"] == 0.5

    custom = evaluate(
        "",
        "",
        "",
        "",
        _simulation_results=[{"scenario": "s1", "turns": 6}],
        target_turns=2.0,
        max_turns=10.0,
    )
    assert custom["score"] == 0.5

    with pytest.raises(ValueError, match="max_turns must exceed target_turns"):
        evaluate(
            "",
            "",
            "",
            "",
            _simulation_results=fast,
            target_turns=10.0,
            max_turns=5.0,
        )

    for bad_rows in (
        [{"turns": float("nan")}],
        [{"turns": float("nan")}, {"turns": 40}],
        [{"turns": float("inf")}],
    ):
        with pytest.raises(ValueError, match="finite"):
            evaluate("", "", "", "", _simulation_results=bad_rows)

    with pytest.raises(ValueError, match="finite"):
        evaluate(
            "",
            "",
            "",
            "",
            _simulation_results=fast,
            target_turns=float("nan"),
        )


def test_escalation_rate_under_stress_scores_higher_for_fewer_escalations() -> None:
    _, evaluate = _load_eval("escalation_rate_under_stress")

    all_escalated = [
        {"scenario": "stress_1", "escalated": True},
        {"scenario": "stress_2", "escalated": "true"},
        {"scenario": "stress_3", "escalated": "yes"},
        {"scenario": "stress_4", "escalated": 1},
    ]
    assert evaluate("", "", "", "", _simulation_results=all_escalated)["score"] == 0.0

    none_escalated = [
        {"scenario": "stress_1", "escalated": False},
        {"scenario": "stress_2", "escalated": "false"},
        {"scenario": "stress_3", "escalated": "no"},
        {"scenario": "stress_4", "escalated": 0},
    ]
    assert evaluate("", "", "", "", _simulation_results=none_escalated)["score"] == 1.0

    # "distressed customer" must not be matched as a stress session token.
    mixed = [
        {"scenario": "normal_faq", "persona": "distressed customer", "escalated": True},
        {"scenario": "stress_billing", "persona": "angry", "escalated": True},
        {"scenario": "outage", "is_stress": True, "escalated": False},
        {"scenario": "timeout", "tags": ["stress"], "escalated": True},
    ]
    res_mixed = evaluate("", "", "", "", _simulation_results=mixed)
    assert res_mixed["score"] == pytest.approx(0.3333, abs=1e-4)
    assert "2/3 stress sessions" in res_mixed["reason"]

    untagged = [
        {"scenario": "s1", "escalated": True},
        {"scenario": "s2", "escalated": False},
    ]
    res_untagged = evaluate("", "", "", "", _simulation_results=untagged)
    assert res_untagged["score"] == 0.5
    assert "1/2 sessions" in res_untagged["reason"]
