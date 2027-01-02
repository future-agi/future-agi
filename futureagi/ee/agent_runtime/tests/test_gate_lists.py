"""The lists the gate runs are made of name files and tests that exist."""

from __future__ import annotations

import ast
import re
from functools import cache

import pytest

from ee.agent_runtime.tests.engine_under_test import FUTUREAGI, GATE_FILES, _listed
from ee.agent_runtime.tests.python_only import OPEN_FAULTS, PYTHON_ONLY

WORKFLOW = FUTUREAGI.parent / ".github/workflows/omega-engine-gates.yml"
SCRIPT = FUTUREAGI / ".ci/engine-gates.sh"


@cache
def _tests_in(file: str) -> dict[str, str]:
    """Test names of a file with their source, methods as ``Class::test``."""
    source = (FUTUREAGI / file).read_text(encoding="utf-8")
    found = {}
    for node in ast.parse(source).body:
        inside = node.body if isinstance(node, ast.ClassDef) else [node]
        prefix = f"{node.name}::" if isinstance(node, ast.ClassDef) else ""
        for one in inside:
            if isinstance(one, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found[prefix + one.name] = ast.get_source_segment(source, one) or ""
    return found


def _exists(nodeid: str) -> bool:
    file, _, test = nodeid.partition("::")
    name = test.partition("[")[0]
    return name.rpartition("::")[2].startswith("test_") and name in _tests_in(file)


def test_every_gate_file_is_there_once():
    assert len(set(GATE_FILES)) == len(GATE_FILES)
    assert [file for file in GATE_FILES if not _tests_in(file)] == []


@pytest.mark.parametrize("test", [*PYTHON_ONLY, *OPEN_FAULTS])
def test_a_test_that_is_left_out_is_a_gate(test):
    assert _exists(test)
    assert test.partition("::")[0] in GATE_FILES


@pytest.mark.parametrize("test", PYTHON_ONLY)
def test_its_rule_is_held_by_another_test_on_v2(test):
    rule = PYTHON_ONLY[test]
    assert rule.why and _exists(rule.on_v2)
    assert _listed(rule.on_v2, {**PYTHON_ONLY, **OPEN_FAULTS}) is None


def test_a_case_or_a_whole_test_can_be_left_out():
    tests = {"a.py::test_x": 1, "a.py::test_y[one]": 2}
    assert _listed("a.py::test_x[one]", tests) == "a.py::test_x"
    assert _listed("a.py::test_y[one]", tests) == "a.py::test_y[one]"
    assert _listed("a.py::test_y[two]", tests) is None
    assert _listed("a.py::test_xy", tests) is None


def test_the_workflow_runs_the_script_on_both_v2_engines():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert f"bash {SCRIPT.relative_to(FUTUREAGI)}" in workflow
    engines = re.search(r"engine: \[(.+)\]", workflow)
    assert engines and engines[1].split(", ") == ["python_v2", "omega"]
    assert "gate_files.txt" in SCRIPT.read_text(encoding="utf-8")
