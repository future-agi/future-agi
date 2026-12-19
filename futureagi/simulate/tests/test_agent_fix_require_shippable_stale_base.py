"""Unit tests for stale-base refusal in agent_fix_runs.require_shippable."""

from __future__ import annotations

import ast
from pathlib import Path

RUNS_PATH = Path(__file__).resolve().parents[1] / "services" / "agent_fix_runs.py"


def test_require_shippable_checks_agent_moved_on_before_allowing_ship() -> None:
    """AST guard: require_shippable invokes agent_moved_on and raises fix_base_moved."""
    tree = ast.parse(RUNS_PATH.read_text(encoding="utf-8"))
    fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "require_shippable"
    )
    called_names = {
        node.func.id
        for node in ast.walk(fn)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    string_literals = {
        node.value
        for node in ast.walk(fn)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert "agent_moved_on" in called_names
    assert "fix_base_moved" in string_literals


def test_require_shippable_refuses_stale_epoch_when_agent_moved_on(monkeypatch) -> None:
    """A finished winner whose environment default moved on is refused with 409 fix_base_moved."""
    from types import SimpleNamespace

    import pytest

    from simulate.models import AgentFixCandidate, AgentFixRun
    from simulate.services import agent_fix_runs
    from simulate.services.hosted_harness_gateway import HostedHarnessError

    fix_run = SimpleNamespace(
        state=AgentFixRun.State.READY,
        closed_as="",
        base_agent_version_id="ver-1",
        base_agent_version=SimpleNamespace(version_number=1),
        environment=SimpleNamespace(
            agent_version_id="ver-2",
            agent_version=SimpleNamespace(version_number=2),
        ),
    )
    candidate = SimpleNamespace(
        fix_run=fix_run,
        outcome=AgentFixCandidate.Outcome.WINNER,
        agent_version_id="ver-cand",
    )

    monkeypatch.setattr(
        "simulate.selectors.agent_fix.agent_moved_on",
        lambda run: True,
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        agent_fix_runs.require_shippable(candidate, override_reason="")

    assert exc_info.value.code == "fix_base_moved"
    assert exc_info.value.status_code == 409
    assert "re-check" in str(exc_info.value).lower()


def test_require_shippable_allows_current_base_winner(monkeypatch) -> None:
    """A finished winner whose environment default has not moved on remains shippable."""
    from types import SimpleNamespace

    from simulate.models import AgentFixCandidate, AgentFixRun
    from simulate.services import agent_fix_runs

    fix_run = SimpleNamespace(
        state=AgentFixRun.State.READY,
        closed_as="",
        base_agent_version_id="ver-1",
        base_agent_version=SimpleNamespace(version_number=1),
        environment=SimpleNamespace(
            agent_version_id="ver-1",
            agent_version=SimpleNamespace(version_number=1),
        ),
    )
    candidate = SimpleNamespace(
        fix_run=fix_run,
        outcome=AgentFixCandidate.Outcome.WINNER,
        agent_version_id="ver-cand",
    )

    monkeypatch.setattr(
        "simulate.selectors.agent_fix.agent_moved_on",
        lambda run: False,
    )
    monkeypatch.setattr(agent_fix_runs, "is_outside_attempt", lambda run: False)
    monkeypatch.setattr(
        agent_fix_runs,
        "eval_review",
        lambda run: SimpleNamespace(grading="complete"),
    )

    agent_fix_runs.require_shippable(candidate, override_reason="")
