"""Replay histories recorded on temporalio 1.21.1 against the current workflow code (no nondeterminism)."""

import json

import pytest
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner

from tfc.temporal.tests.replay.other import harness

HISTORIES = sorted(harness.HISTORY_DIR.glob("*.json"))

# Known SDK-level incompatibility (temporalio 1.21.1 -> 1.35.0): a workflow cancelled while it sits in
# ``workflow.sleep`` and then issues more commands. 1.35.0 expects a TIMER_CANCELED event that histories recorded
# on 1.21.1 do not contain, so replay raises NondeterminismError ("Timer machine does not handle this event").
# Kept as strict xfail so the evidence stays visible and the entry must be removed once the behaviour is resolved.
CANCEL_DURING_SLEEP = {
    "simorch-rr-cancelled-current",
    "simorch-rr-cancelled-legacy",
    "simorch-te-cancelled-current",
}


def _replayer() -> Replayer:
    return Replayer(
        workflows=harness.replay_workflow_classes(),
        workflow_runner=UnsandboxedWorkflowRunner(),
    )


def test_histories_are_present():
    # Every recorded case has a current-code history, and every legacy-capable case has a pre-patch one.
    names = {p.stem for p in HISTORIES}
    for case in harness.all_cases():
        assert f"{case.id}-current" in names, case.id
        if case.legacy:
            assert f"{case.id}-legacy" in names, case.id


def _param(path):
    marks = []
    if path.stem in CANCEL_DURING_SLEEP:
        marks.append(
            pytest.mark.xfail(
                strict=True,
                reason="cancel during workflow.sleep: 1.35.0 expects TIMER_CANCELED absent from 1.21.1 histories",
            )
        )
    return pytest.param(path, id=path.stem, marks=marks)


@pytest.mark.parametrize("path", [_param(p) for p in HISTORIES])
async def test_recorded_history_replays_without_nondeterminism(path):
    from temporalio.client import WorkflowHistory

    history = WorkflowHistory.from_json(path.stem, json.loads(path.read_text()))
    result = await _replayer().replay_workflow(history, raise_on_replay_failure=False)
    assert result.replay_failure is None, f"{path.stem}: {result.replay_failure!r}"
