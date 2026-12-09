"""OME-172 guard: every method the engine calls on an evaluator exists on AgentEvaluator.

An EE import once dropped AgentEvaluator.run_protect_runtime while
evaluations/engine/runner.py still called it, so every SDK v1 Protect call
raised AttributeError. Reading the call sites from source means a future
import cannot drop a method silently.
"""

import ast
import inspect

import pytest

from evaluations import charge_boundary
from evaluations.engine import runner

# Names that hold the evaluator object in the engine's execution path.
EVALUATOR_NAMES = {"evaluator", "eval_instance"}


def _called_methods(module):
    """Method names called on, or read from, an evaluator-named variable."""
    tree = ast.parse(inspect.getsource(module))
    names = set()
    for node in ast.walk(tree):
        # evaluator.method(...) and run = evaluator.run
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in EVALUATOR_NAMES
            and isinstance(node.ctx, ast.Load)
        ):
            names.add(node.attr)
    return names


# Attributes read through getattr(..., default) are optional by design, and
# plain data attributes are not part of the method contract.
OPTIONAL_OR_DATA = {"paid_call_started"}


def _required(module):
    return sorted(_called_methods(module) - OPTIONAL_OR_DATA)


def test_the_runner_calls_the_protect_runtime_entry():
    # Not vacuous: the guard must actually see the runner's call sites.
    assert "run_protect_runtime" in _called_methods(runner)
    assert "run" in _called_methods(charge_boundary)


@pytest.mark.requires_ee
@pytest.mark.parametrize("name", _required(runner) + _required(charge_boundary))
def test_agent_evaluator_has_every_method_the_engine_calls(name):
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    member = getattr(AgentEvaluator, name, None)
    assert callable(member), (
        f"evaluations.engine calls evaluator.{name}() but AgentEvaluator "
        f"has no such method"
    )
