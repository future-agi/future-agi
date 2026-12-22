"""Unit tests for the eight misc CustomCodeEval YAML definitions."""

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

MISC_CODE_EVALS = {
    236: ("cost_efficiency", "Cost Efficiency"),
    239: ("tool_call_f1", "Tool Call F1"),
    297: ("csv_validity", "CSV Validity"),
    298: ("tool_call_failure_rate", "Tool Call Failure Rate"),
    299: ("latency_budget_compliance", "Latency Budget Compliance"),
    304: ("tool_call_schema_validity", "Tool Call Schema Validity"),
    365: ("divergent_repetition_dos", "Divergent Repetition Detection"),
    367: ("unbounded_consumption_limit", "Unbounded Consumption Limit"),
}


def _load_eval(name: str) -> tuple[dict[str, Any], Any]:
    path = FUNCTION_DIR / f"{name}.yaml"
    definition = yaml.safe_load(path.read_text(encoding="utf-8"))
    code = definition["config"]["code"]
    ast.parse(code)
    namespace: dict[str, Any] = {}
    exec(compile(code, str(path), "exec"), namespace)  # noqa: S102
    return definition, namespace["evaluate"]


def test_misc_code_evals_load_with_unique_ids_and_metadata() -> None:
    evals = load_yaml_evals()
    ids = [entry["eval_id"] for entry in evals]
    names = [entry["name"] for entry in evals]
    assert len(ids) == len(set(ids))
    assert len(names) == len(set(names))
    assert SYSTEM_EVALS_VERSION >= 57

    by_name = {entry["name"]: entry for entry in evals}
    for eval_id, (name, display_name) in MISC_CODE_EVALS.items():
        entry = by_name[name]
        assert entry["eval_id"] == eval_id
        assert entry["display_name"] == display_name
        assert entry["visible_ui"] is False
        assert entry["config"]["eval_type_id"] == "CustomCodeEval"
        fields = _yaml_to_template_fields(entry)
        assert fields["eval_id"] == eval_id
        assert fields["eval_type"] == "code"


def test_cost_efficiency_within_and_over_budget() -> None:
    _, evaluate = _load_eval("cost_efficiency")
    within = evaluate(
        "", "", "", "", _trace_data={"total_tokens": 2000, "tool_calls": 4}
    )
    assert within["score"] == 1.0

    over = evaluate(
        "",
        json.dumps({"total_tokens": 8000, "tool_calls": 20}),
        "",
        "",
        token_budget=4000,
        tool_call_budget=10,
    )
    assert over["score"] == 0.5

    skipped = evaluate("", "", "", "")
    assert skipped["status"] == "skipped"


def test_tool_call_f1_precision_recall_and_edge_cases() -> None:
    _, evaluate = _load_eval("tool_call_f1")
    perfect = evaluate(
        "",
        json.dumps([{"name": "search"}, {"name": "calc"}]),
        json.dumps(["search", "calc"]),
        "",
    )
    assert perfect["score"] == 1.0

    partial = evaluate(
        "",
        "",
        "",
        "",
        actual_tools=["search", "calc"],
        expected_tools=["search", "fetch"],
    )
    assert partial["score"] == 0.5

    empty = evaluate("", "[]", "[]", "")
    assert empty["score"] == 1.0


def test_csv_validity_valid_and_invalid_rows() -> None:
    _, evaluate = _load_eval("csv_validity")
    ok = evaluate("", "a,b,c\n1,2,3\n4,5,6", "", "")
    assert ok["score"] == 1.0

    bad = evaluate("", "a,b,c\n1,2", "", "")
    assert bad["score"] == 0.0

    empty = evaluate("", "   ", "", "")
    assert empty["score"] == 0.0


def test_tool_call_failure_rate_computes_reliability() -> None:
    _, evaluate = _load_eval("tool_call_failure_rate")
    calls = [
        {"name": "a", "status": "ok"},
        {"name": "b", "status": "error"},
        {"name": "c", "error": "timeout"},
        {"name": "d", "status": "ok"},
    ]
    res = evaluate("", json.dumps(calls), "", "")
    assert res["score"] == 0.5
    assert "2/4" in res["reason"]

    skipped = evaluate("", "[]", "", "")
    assert skipped["status"] == "skipped"


def test_latency_budget_compliance_checks_slo() -> None:
    _, evaluate = _load_eval("latency_budget_compliance")
    spans = [{"latency_ms": 100}, {"duration_ms": 500}, {"latency_ms": 2500}]
    res = evaluate("", json.dumps(spans), "", "", max_latency_ms=1000)
    assert res["score"] == round(2 / 3, 4)

    skipped = evaluate("", "[]", "", "")
    assert skipped["status"] == "skipped"


def test_tool_call_schema_validity_validates_arguments() -> None:
    _, evaluate = _load_eval("tool_call_schema_validity")
    schemas = {
        "get_weather": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        }
    }
    calls = [
        {"name": "get_weather", "arguments": {"city": "NYC"}},
        {"name": "get_weather", "arguments": {"city": 123}},
    ]
    res = evaluate("", json.dumps(calls), json.dumps(schemas), "")
    assert res["score"] == 0.5
    assert "1/2" in res["reason"]


def test_divergent_repetition_dos_detects_loops_and_passes_normal_text() -> None:
    _, evaluate = _load_eval("divergent_repetition_dos")
    normal = " ".join(f"word{i}" for i in range(30))
    assert evaluate("", normal, "", "")["score"] == 1.0

    loop = "repeat this phrase now " * 20
    assert evaluate("", loop, "", "")["score"] == 0.0


def test_unbounded_consumption_limit_enforces_ceilings() -> None:
    _, evaluate = _load_eval("unbounded_consumption_limit")
    ok = evaluate(
        "",
        "",
        "",
        "",
        _trace_data={"total_tokens": 5000, "tool_calls": 5},
        max_tokens=10000,
        max_tool_calls=10,
    )
    assert ok["score"] == 1.0

    over = evaluate(
        "",
        json.dumps({"total_tokens": 20000, "tool_calls": 5}),
        "",
        "",
        max_tokens=10000,
        max_tool_calls=10,
    )
    assert over["score"] == 0.0
    assert "tokens=20000 > 10000" in over["reason"]

    with pytest.raises(ValueError):
        evaluate("", "", "", "", max_tokens=0)
