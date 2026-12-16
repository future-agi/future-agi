"""Collects the eval gate Action's unit tests in the backend test run.

The Action lives outside ``futureagi/`` (integrations/github-action/eval-gate),
so the backend shards would not pick its tests up on their own. This module
loads that test file by path and re-exports its test classes, so pytest runs
them here. They need no Django and no network.
"""

import importlib.util
import sys
from pathlib import Path

_ACTION_TESTS = (
    Path(__file__).resolve().parents[3]
    / "integrations"
    / "github-action"
    / "eval-gate"
    / "tests"
    / "test_eval_gate.py"
)

_SPEC = importlib.util.spec_from_file_location("eval_gate_action_tests", _ACTION_TESTS)
_MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules["eval_gate_action_tests"] = _MODULE
_SPEC.loader.exec_module(_MODULE)

# Re-export the test classes and functions and the module's fixtures
# (including its autouse one), so pytest collects them as if defined here.
globals().update(
    {name: value for name, value in vars(_MODULE).items() if not name.startswith("_")}
)
