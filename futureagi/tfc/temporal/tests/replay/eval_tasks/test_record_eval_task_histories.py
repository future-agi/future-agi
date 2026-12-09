"""Re-records the eval-task histories. Skipped unless REPLAY_RECORD_OUT is set.

Run it with the OLD SDK (temporalio 1.21.1) to refresh the committed histories:
    REPLAY_RECORD_OUT=$PWD/tfc/temporal/tests/replay/eval_tasks/histories \
        pytest tfc/temporal/tests/replay/eval_tasks/test_record_eval_task_histories.py -p no:xdist
It starts a local Temporal test server (downloaded on first use).
"""

import importlib.metadata
import os
from pathlib import Path

import pytest
from replay_eval_tasks_harness import record_all

pytestmark = pytest.mark.skipif(
    not os.environ.get("REPLAY_RECORD_OUT"), reason="recording is opt-in"
)


async def test_record_all_scenarios():
    out = Path(os.environ["REPLAY_RECORD_OUT"])
    manifest = await record_all(out, importlib.metadata.version("temporalio"))
    assert manifest
