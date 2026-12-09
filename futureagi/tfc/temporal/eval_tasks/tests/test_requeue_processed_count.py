"""A drain counts an entry in ``processed`` once, when its run finishes it.

A chained entry whose upstream is in flight is handed back to pending
(``run_entry`` returns "pending") and claimed again later, and a run that
finds its task paused gives the entry back ("paused"); a retried attempt
whose first attempt already handed the entry back finds its claim gone
("reclaimed"). None is a finished entry, so a requeue cycle does not inflate
the count.
"""

import pytest
from asgiref.sync import async_to_sync

from tfc.temporal.eval_tasks import workflows
from tfc.temporal.eval_tasks.types import ContinuousDrainState, EvalTaskWorkflowInput


@pytest.fixture
def drain(monkeypatch):
    """Two entries: ``a`` is handed back three times, then completes; ``b``
    completes at once. Claims hand back whatever is still pending."""
    outcomes = {
        "a": ["pending", "paused", "reclaimed", "completed"],
        "b": ["completed"],
    }
    pending = ["a", "b"]
    claims = []

    async def nothing(*args, **kwargs):
        return None

    async def reconciled(*args, **kwargs):
        return True

    async def active(*args, **kwargs):
        return {"active": bool(pending), "status": "running"}

    async def claim(task_id, n):
        batch, pending[:] = list(pending), []
        claims.append(batch)
        return {"entry_ids": batch}

    async def finalize(task_id):
        return {"finalized": True, "status": "completed"}

    async def execute(name, arg, **kwargs):
        assert name == "run_eval_entry_activity", name
        status = outcomes[arg.entry_id].pop(0)
        if status != "completed":
            pending.append(arg.entry_id)
        return {"entry_id": arg.entry_id, "status": status}

    for name in ("_apply_labels", "_mark_running", "_reap", "_reconcile"):
        monkeypatch.setattr(workflows, name, nothing)
    monkeypatch.setattr(workflows, "_reconcile_continuous", reconciled)
    monkeypatch.setattr(workflows, "_task_state", active)
    monkeypatch.setattr(workflows, "_claim", claim)
    monkeypatch.setattr(workflows, "_finalize_outcome", finalize)
    monkeypatch.setattr(workflows, "_set_status", lambda *args: None)
    monkeypatch.setattr(workflows, "_should_continue_as_new", lambda *args: False)
    monkeypatch.setattr(workflows.workflow, "execute_activity", execute)
    monkeypatch.setattr(workflows.workflow, "patched", lambda *args: True)
    return claims


def test_historical_drain_counts_a_requeued_entry_once(drain, monkeypatch):
    async def active(*args, **kwargs):
        return {"active": True, "status": "running"}

    # Stays active, so the drain ends on an empty claim and finalizes.
    monkeypatch.setattr(workflows, "_task_state", active)
    out = async_to_sync(workflows.HistoricalEvalTaskWorkflow()._run)(
        EvalTaskWorkflowInput(task_id="task", already_reconciled=True)
    )

    assert drain == [["a", "b"], ["a"], ["a"], ["a"], []]
    assert out.status == workflows.WF_STATUS_COMPLETED
    assert out.processed == 2


def test_continuous_drain_counts_a_requeued_entry_once(drain):
    state = ContinuousDrainState(task_id="task")
    async_to_sync(workflows.ContinuousEvalTaskWorkflow()._run)(state)

    assert drain == [["a", "b"], ["a"], ["a"], ["a"]]
    assert state.processed == 2
