"""The ask code reaches ``ee`` only through ``simulate.ee_boundary``, and each
boundary function gives the open build's answer when its ``ee`` code is absent.

Absence is simulated by setting the module to None in ``sys.modules``, which makes
its import raise ImportError exactly as on a build without ``ee/``.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate import ee_boundary

SIMULATE = Path(ee_boundary.__file__).resolve().parent
ASK_MODULES = (
    "services/ask_engine.py",
    "services/ask_selection.py",
    "services/call_evidence.py",
    "services/run_asks.py",
    "selectors/run_asks.py",
    "serializers/run_ask.py",
    "views/run_asks.py",
    "models/ask.py",
    "models/eval_result_store.py",
    "migrations/0138_simulate_ask_and_eval_result.py",
)


def _ee_imports(path: Path) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] == "ee"]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if (node.module or "").split(".")[0] == "ee":
                found.append(node.module)
    return found


@pytest.mark.parametrize("module", ASK_MODULES)
def test_the_ask_code_imports_no_ee_module_but_through_the_boundary(module):
    assert _ee_imports(SIMULATE / module) == []


def _absent(*modules):
    return patch.dict("sys.modules", dict.fromkeys(modules))


def test_without_billing_nothing_is_metered():
    with _absent("ee.usage.services.metering", "ee.usage.exceptions"):
        assert ee_boundary.eval_usage_check("org", "call") is None
        assert ee_boundary.is_usage_limit(RuntimeError("no")) is False


def test_without_the_agent_evaluator_nothing_is_cut_and_nothing_is_offered():
    with _absent(
        "ee.evals.llm.agent_evaluator.evaluator",
        "ee.evals.llm.agent_evaluator.context.budget",
    ):
        assert ee_boundary.agent_message_too_large("x", {"a": "b"}, "mustache") is False
        assert ee_boundary.agent_criteria_read_context("x", None) is True


def test_without_the_decision_models_code_nothing_is_too_large():
    template = SimpleNamespace(config={"rule_prompt": "x"}, choice_scores={})
    with _absent("ee.evals.llm.custom_prompt_evaluator.rendering", "ee.jev.mapping"):
        assert ee_boundary.decision_input_too_large("jev-latest", template, {}) is False


def test_without_the_describers_a_failure_is_not_described():
    with _absent("ee.decisions.errors", "ee.jev.errors"):
        assert ee_boundary.describe_evaluator_failure(RuntimeError("x")) is None


def test_with_billing_a_usage_limit_is_recognised():
    exceptions = pytest.importorskip("ee.usage.exceptions")
    refusal = exceptions.UsageLimitExceeded.__new__(exceptions.UsageLimitExceeded)

    assert ee_boundary.is_usage_limit(refusal) is True
    assert ee_boundary.is_usage_limit(RuntimeError("no")) is False
