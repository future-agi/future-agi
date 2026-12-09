"""Test-only workflows and stub activities that exercise ``ControlledRun``.

``ControlledRun`` is a mixin; the real workflows that use it are covered by the
experiments group. These harness workflows drive the mixin's own commands
(bind, persist, checkpoint, complete) with deterministic stub activities.
"""

import asyncio
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.worker.workflow_sandbox import (
    SandboxedWorkflowRunner,
    SandboxRestrictions,
)

with workflow.unsafe.imports_passed_through():
    from tfc.temporal.experiments.run_control import ControlledRun


def sandbox_runner() -> SandboxedWorkflowRunner:
    """Pass the ``tfc`` package through so the sandbox never re-imports Django."""
    return SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules("tfc")
    )


WORKFLOW_NAME = "RunControlReplayHarness"
TASK_QUEUE = "run-control-replay"


@activity.defn(name="bind_experiment_run_activity")
async def stub_bind(data: dict) -> None:
    return None


@activity.defn(name="persist_experiment_run_state_activity")
async def stub_persist(data: dict) -> None:
    return None


@activity.defn(name="run_control_replay_pending_activity")
async def stub_pending(label: str) -> str:
    return f"done:{label}"


ACTIVITIES = [stub_bind, stub_persist, stub_pending]


@workflow.defn(name=WORKFLOW_NAME)
class RunControlReplayHarness(ControlledRun):
    """Current code: binds run control, optionally parks at a checkpoint."""

    def __init__(self):
        super().__init__()
        self._proceed = False

    @workflow.signal
    def proceed(self):
        self._proceed = True

    @workflow.run
    async def run(self, params: dict) -> dict:
        await self.bind_control("exp-synthetic-1", "cfg-synthetic-1", "prompt")
        await workflow.wait_condition(lambda: self._proceed)
        pending = [
            asyncio.ensure_future(
                workflow.execute_activity(
                    "run_control_replay_pending_activity",
                    label,
                    start_to_close_timeout=timedelta(seconds=30),
                )
            )
            for label in params.get("pending", [])
        ]
        await self.control_checkpoint(pending)
        await self.complete_control()
        return self.run_control()


@workflow.defn(name=WORKFLOW_NAME)
class LegacyRunControlReplayHarness(ControlledRun):
    """Pre-patch shape: never calls ``bind_control``, so no marker is recorded.

    Histories from workflows started before "cooperative-run-control-v1"
    contain no marker and no bind/persist activities.
    """

    def __init__(self):
        super().__init__()
        self._proceed = False

    @workflow.signal
    def proceed(self):
        self._proceed = True

    @workflow.run
    async def run(self, params: dict) -> dict:
        await workflow.wait_condition(lambda: self._proceed)
        pending = [
            asyncio.ensure_future(
                workflow.execute_activity(
                    "run_control_replay_pending_activity",
                    label,
                    start_to_close_timeout=timedelta(seconds=30),
                )
            )
            for label in params.get("pending", [])
        ]
        await asyncio.gather(*pending)
        return {"status": "UNAVAILABLE"}
