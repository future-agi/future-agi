"""Every place that looks an evaluator class up by name on the evaluators module
and builds it outside the engine is known, and refuses a decision model first.

The engine builds evaluators through create_eval_instance. A class taken from
the evaluators module by a name held in a variable, and built there, does not
pass through it. This lists those places; a new one fails here until it is
placed. The search reads source files only, so it runs without the enterprise
folder too (its places are then simply absent).
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

# Path (from the backend root) -> what the place does with the class.
PLACED = {
    # The engine's own registry: create_eval_instance builds what it returns.
    "evaluations/engine/registry.py": "engine",
    # The agent prompt optimiser's fallbacks: each refuses a decision model
    # before it builds the class.
    "ee/agenthub/fix_your_agent/fix_your_agent.py": "refuses",
    "ee/agenthub/fix_your_agent/direct_evaluator.py": "refuses",
}

MODULE = "agentic_eval.core_evals.fi_evals"
ALIASES = (
    re.compile(rf"^\s*import {re.escape(MODULE)} as (\w+)", re.M),
    re.compile(
        r"^\s*from agentic_eval\.core_evals import fi_evals(?: as (\w+))?", re.M
    ),
)


def _lookups(source):
    names = set()
    for pattern in ALIASES:
        for match in pattern.finditer(source):
            names.add(match.group(1) or "fi_evals")
    if not names:
        return []
    by_name = re.compile(
        rf"getattr\(\s*({'|'.join(map(re.escape, names))})\s*,\s*(?![\"'])"
    )
    return by_name.findall(source)


def _python_files():
    for path in ROOT.rglob("*.py"):
        relative = path.relative_to(ROOT).as_posix()
        if "/tests/" in f"/{relative}" or "/migrations/" in relative:
            continue
        if relative.startswith((".venv/", "node_modules/")):
            continue
        yield relative, path


def test_every_evaluator_class_looked_up_by_name_is_placed():
    found = {
        relative
        for relative, path in _python_files()
        if _lookups(path.read_text(encoding="utf-8", errors="ignore"))
    }
    assert found <= set(PLACED), sorted(found - set(PLACED))
    assert "evaluations/engine/registry.py" in found


def test_each_placed_fallback_refuses_a_decision_model_before_building():
    for relative, role in PLACED.items():
        path = ROOT / relative
        if role != "refuses" or not path.exists():
            continue
        source = path.read_text(encoding="utf-8")
        refusal = source.find("refuse_decision_model(")
        built = source.find("eval_class(**config)")
        assert refusal != -1, relative
        assert built != -1, relative
        assert refusal < built, relative
