"""With the switch off an evaluation loads none of the modules of a v2 run."""

import ast
import sys
from pathlib import Path

from ee.evals.llm.agent_evaluator import evaluator as evaluator_module
from ee.evals.llm.agent_evaluator.tests.v2_judge import LEGACY, PASS, V2, judge

PACKAGE = "ee.evals.llm.agent_evaluator"
V2_MODULES = [
    f"{PACKAGE}.answer_check",
    f"{PACKAGE}.engine_record",
    f"{PACKAGE}.inputs_v2",
    f"{PACKAGE}.prompts_v2",
    "ee.agent_runtime.omega_driver",
    "ee.agent_runtime.policy",
    "ee.agent_runtime.run_record",
    "ee.agent_runtime.transcript",
    "ee.falcon_ai.toolkit",
]


def test_the_evaluator_names_no_v2_module_when_it_is_loaded():
    tree = ast.parse(Path(evaluator_module.__file__).read_text())
    loaded = {node.module for node in tree.body if isinstance(node, ast.ImportFrom)}

    assert f"{PACKAGE}.prompts" in loaded
    assert not loaded & set(V2_MODULES)


def test_a_run_with_the_switch_off_loads_no_v2_module(monkeypatch):
    for name in V2_MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)

    def loaded():
        return [name for name in V2_MODULES if name in sys.modules]

    run = {
        "inputs": {"output": "", "row_context": {"a": 1}, "required_keys": ["output"]}
    }
    off = judge([PASS], engine=LEGACY, rule_prompt="{{output}} {{row.a}}", **run)
    assert (off.verdict, loaded()) == ("Pass", [])

    on = judge([PASS], engine=V2, rule_prompt="{{output}} {{row.a}}", **run)
    assert on.verdict == "Pass" and len(loaded()) > 4
