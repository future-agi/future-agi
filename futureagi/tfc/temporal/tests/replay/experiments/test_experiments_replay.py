"""Replay of recorded experiment-workflow histories on the installed SDK.

The histories under ``histories/`` were recorded on temporalio 1.21.1 by
``exp_replay_harness.py`` (see its docstring). Each must replay through the
current workflow classes with no nondeterminism error. No database or network
service is needed: the replayer drives the workflow code from the recorded
events only.
"""

import json

import exp_replay_harness as harness
import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner

pytestmark = pytest.mark.unit

FILES = harness.history_files()


def _replayer():
    return Replayer(
        workflows=harness.workflow_classes(),
        workflow_runner=UnsandboxedWorkflowRunner(),
    )


def test_histories_are_present_for_every_workflow_type():
    types = {p.name.split(".")[1] for p in FILES}
    assert types == {cls.__name__ for cls in harness.workflow_classes()}
    assert len(FILES) >= 90


@pytest.mark.parametrize("path", FILES, ids=[p.name[:-5] for p in FILES])
async def test_recorded_history_replays(path):
    await harness.replay_file(path)


async def test_replay_rejects_a_history_that_no_longer_matches_the_code():
    """The check bites: renaming one recorded activity makes replay fail."""
    path = (
        harness.HISTORY_DIR / "prompt_v2_rows_evals.ProcessPromptV2Workflow.root.json"
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    for event in data["events"]:
        attrs = event.get("activityTaskScheduledEventAttributes")
        if attrs and attrs["activityType"]["name"] == "check_column_status_activity":
            attrs["activityType"]["name"] = "some_other_activity"
            break
    else:  # pragma: no cover
        pytest.fail("recorded history has no check_column_status_activity")
    history = WorkflowHistory.from_json("replay-prompt_v2_rows_evals", json.dumps(data))
    with pytest.raises(Exception) as err:
        await _replayer().replay_workflow(history)
    assert "Nondeterminism" in type(err.value).__name__ or "TMPRL1100" in str(err.value)
