"""Replay histories recorded on temporalio 1.21.1 through the current code.

The histories under ``histories/`` were produced by ``record.py`` on
temporalio 1.21.1. Replaying them with the locked SDK proves workflows that
started before the SDK upgrade keep replaying, including through the
``cooperative-run-control-v1`` patch site in ``ControlledRun.bind_control``.
"""

import base64
import json
from pathlib import Path

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer
from temporalio.workflow import NondeterminismError

from tfc.temporal.tests.replay.run_control.harness import (
    RunControlReplayHarness,
    sandbox_runner,
)

HISTORY_DIR = Path(__file__).parent / "histories"
HISTORY_FILES = sorted(HISTORY_DIR.glob("*.json"))
PATCH_ID = "cooperative-run-control-v1"


def _load(path: Path) -> WorkflowHistory:
    return WorkflowHistory.from_json(f"replay-{path.stem}", path.read_text())


def _patch_ids(path: Path) -> list[str]:
    ids = []
    for event in json.loads(path.read_text())["events"]:
        attrs = event.get("markerRecordedEventAttributes")
        if attrs and "patch-data" in attrs.get("details", {}):
            data = attrs["details"]["patch-data"]["payloads"][0]["data"]
            ids.append(json.loads(base64.b64decode(data))["id"])
    return ids


def _replayer() -> Replayer:
    return Replayer(
        workflows=[RunControlReplayHarness], workflow_runner=sandbox_runner()
    )


def test_histories_present():
    names = {p.stem for p in HISTORY_FILES}
    assert {"post_patch_complete", "pre_patch_complete"} <= names
    assert len(names) >= 6


@pytest.mark.parametrize("path", HISTORY_FILES, ids=lambda p: p.stem)
def test_recorded_history_shape(path):
    ids = _patch_ids(path)
    if path.stem.startswith("pre_patch"):
        assert ids == []
    else:
        assert ids == [PATCH_ID]
    # Recorded on the pre-upgrade SDK.
    assert '"sdkVersion": "1.21.1"' in path.read_text()


@pytest.mark.parametrize("path", HISTORY_FILES, ids=lambda p: p.stem)
async def test_recorded_history_replays(path):
    result = await _replayer().replay_workflow(_load(path))
    assert result.replay_failure is None


async def test_altered_history_is_rejected():
    path = HISTORY_DIR / "post_patch_stop_resume.json"
    text = path.read_text()
    assert "persist_experiment_run_state_activity" in text
    # Same history shape, but the recorded command no longer matches the code.
    altered = text.replace(
        "persist_experiment_run_state_activity", "persist_other_state_activity"
    )
    broken = WorkflowHistory.from_json("replay-altered", altered)
    with pytest.raises(NondeterminismError):
        await _replayer().replay_workflow(broken)
