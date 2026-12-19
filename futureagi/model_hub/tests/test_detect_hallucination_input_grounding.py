"""Regression tests for input-vs-hallucination grounding in detect_hallucination."""

from __future__ import annotations

from pathlib import Path

import yaml

TEMPLATE_PATH = (
    Path(__file__).resolve().parents[1]
    / "system_evals"
    / "agent"
    / "detect_hallucination.yaml"
)


def _load_template() -> dict:
    return yaml.safe_load(TEMPLATE_PATH.read_text(encoding="utf-8"))


def test_detect_hallucination_keeps_contract_fields_and_syncs_prompts():
    template = _load_template()
    assert template["eval_id"] == 89
    assert template["name"] == "detect_hallucination"
    assert template["choices"] == ["Passed", "Failed"]
    assert template["criteria"] == template["config"]["rule_prompt"]


def test_detect_hallucination_grounds_on_input_and_avoids_blaming_bad_input():
    template = _load_template()
    prompt = template["criteria"]
    lower = prompt.lower()

    assert "<input>{{input}}</input>" in prompt
    assert "<context>{{context}}</context>" in prompt
    assert "incorrect context or input" in lower
    assert "faithfully reflects" in lower or "faithfully reflect" in lower
    assert "context or input" in lower
    assert "beyond what the context and input support" in lower


def test_system_evals_version_bumped_for_detect_hallucination_update():
    from model_hub.management.commands.seed_system_evals import SYSTEM_EVALS_VERSION

    assert SYSTEM_EVALS_VERSION >= 50
