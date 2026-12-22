"""A run of the add-columns workflow started before the cleanup step still replays.

The histories were recorded by running the workflow code on dev, before the
cleanup existed, over a fake add-columns activity: one run whose activity failed
for good, one that completed. The recording worker's host name is replaced.
"""

from pathlib import Path

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner

from tfc.temporal.simulate.workflows import AddScenarioColumnsWorkflow

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    "fixture", ["add-columns-failed-dev.json", "add-columns-completed-dev.json"]
)
async def test_replays_a_history_recorded_before_the_cleanup_step(fixture):
    history = WorkflowHistory.from_json(
        "recorded-on-dev", (FIXTURES / fixture).read_text()
    )
    await Replayer(
        workflows=[AddScenarioColumnsWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history)
