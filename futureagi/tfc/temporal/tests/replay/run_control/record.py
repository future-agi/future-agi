"""Record run-control histories. Run as a script, under the SDK being recorded.

    python tfc/temporal/tests/replay/run_control/record.py OUTDIR

Run from futureagi/. No Django settings are needed.
"""

import asyncio
import json
import sys
import types
import uuid
from pathlib import Path

from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3].parent  # futureagi/
sys.path.insert(0, str(ROOT))


def _bare_package(name: str, path: Path) -> None:
    """Register a package without running its __init__ (which needs Django)."""
    mod = types.ModuleType(name)
    mod.__path__ = [str(path)]
    sys.modules[name] = mod


# run_control.py only needs temporalio; skip the Django-bound package inits.
_bare_package("tfc", ROOT / "tfc")
_bare_package("tfc.temporal", ROOT / "tfc/temporal")
_bare_package("tfc.temporal.experiments", ROOT / "tfc/temporal/experiments")
_bare_package("tfc.temporal.tests", ROOT / "tfc/temporal/tests")
_bare_package("tfc.temporal.tests.replay", ROOT / "tfc/temporal/tests/replay")
_bare_package(
    "tfc.temporal.tests.replay.run_control",
    ROOT / "tfc/temporal/tests/replay/run_control",
)
from tfc.temporal.tests.replay.run_control import harness  # noqa: E402


async def _poll_status(handle, want):
    for _ in range(600):
        if (await handle.query("run_control"))["status"] == want:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"never reached {want}; at {await handle.query('run_control')}"
    )


async def _run(client: Client, cls, name, params, steps):
    async with Worker(
        client,
        task_queue=harness.TASK_QUEUE,
        workflows=[cls],
        activities=harness.ACTIVITIES,
        workflow_runner=harness.sandbox_runner(),
    ):
        handle = await client.start_workflow(
            harness.WORKFLOW_NAME,
            params,
            id=f"run-control-{name}-{uuid.uuid4().hex[:8]}",
            task_queue=harness.TASK_QUEUE,
        )
        await steps(handle)
        await handle.result()
        history = await handle.fetch_history()
        return history.to_json()


async def _plain(h):
    await h.signal("proceed")


async def _stop_then_resume(h):
    await _poll_status(h, "RUNNING")
    await h.signal("set_run_stopped", True)
    await h.signal("proceed")
    await _poll_status(h, "STOPPED")
    await h.signal("set_run_stopped", False)


async def _stop_with_pending(h):
    await _poll_status(h, "RUNNING")
    await h.signal("set_run_stopped", True)
    await h.signal("proceed")
    await _poll_status(h, "STOPPED")
    await h.signal("set_run_stopped", False)


async def _legacy_ignores_stop(h):
    await h.signal("set_run_stopped", True)
    await h.signal("proceed")


async def _stop_resume_twice(h):
    await _poll_status(h, "RUNNING")
    await h.signal("set_run_stopped", True)
    await h.signal("proceed")
    await _poll_status(h, "STOPPED")
    await h.signal("set_run_stopped", False)
    await h.signal("set_run_stopped", True)
    await h.signal("set_run_stopped", False)


SCENARIOS = [
    ("post_patch_complete", harness.RunControlReplayHarness, {}, _plain),
    ("post_patch_stop_resume", harness.RunControlReplayHarness, {}, _stop_then_resume),
    (
        "post_patch_stop_with_pending",
        harness.RunControlReplayHarness,
        {"pending": ["a", "b"]},
        _stop_with_pending,
    ),
    (
        "post_patch_stop_resume_twice",
        harness.RunControlReplayHarness,
        {},
        _stop_resume_twice,
    ),
    ("pre_patch_complete", harness.LegacyRunControlReplayHarness, {}, _plain),
    (
        "pre_patch_with_pending_and_stop_signal",
        harness.LegacyRunControlReplayHarness,
        {"pending": ["a"]},
        _legacy_ignores_stop,
    ),
]


async def main(out: Path):
    out.mkdir(parents=True, exist_ok=True)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        for name, cls, params, steps in SCENARIOS:
            hist = await _run(env.client, cls, name, params, steps)
            (out / f"{name}.json").write_text(
                json.dumps(json.loads(hist), indent=1, sort_keys=True) + "\n"
            )
            print("recorded", name)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
