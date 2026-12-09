"""Replay cases for the simulate runner-queue workflows (stub activities, synthetic ids).

The workflows send every activity to the ``simulation_runner`` queue, but the harness worker listens on a
per-case queue, so each case runs its own activity-only worker on ``simulation_runner`` from inside ``drive``.
None of these workflow modules contains ``workflow.patched(``, so no legacy variant is recorded.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from simulate.temporal.types.agent_fix import AgentFixLaunch, AgentFixWatch
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessPollOutput,
)
from simulate.temporal.types.hosted_runner import (
    BuildRunnerJobOutput,
    RunHostedJobOutput,
)
from tfc.temporal.tests.replay.other.harness import Case

QUEUE = "simulation_runner"


class Ctx:
    def __init__(self, handle):
        self.handle = handle
        self.started = asyncio.Event()


class Do:
    """Script item: run ``fn(ctx)`` first, then return ``value``."""

    def __init__(self, fn: Callable, value: Any = None):
        self.fn = fn
        self.value = value


def fail(type_: str = "StubError", non_retryable: bool = False) -> ApplicationError:
    return ApplicationError("stub failure", type=type_, non_retryable=non_retryable)


def _stub(name: str, script: list, ctx: Ctx):
    """Activity returning ``script`` items in order (the last one repeats)."""
    calls = {"n": 0}

    @activity.defn(name=name)
    async def fn(arg: Any = None) -> Any:
        item = script[min(calls["n"], len(script) - 1)]
        calls["n"] += 1
        if isinstance(item, Do):
            await item.fn(ctx)
            item = item.value
        if isinstance(item, Exception):
            raise item
        return item

    return fn


def make_case(case_id, wf, args, scripts: dict, extra=None, **kw) -> Case:
    async def drive(handle, env):
        ctx = Ctx(handle)
        acts = [_stub(n, s, ctx) for n, s in scripts.items()]
        async with Worker(env.client, task_queue=QUEUE, activities=acts):
            if extra:
                await extra(ctx)
            await handle.result()

    return Case(case_id, wf, args=args, drive=drive, **kw)


async def _send_cancel_signal(ctx: Ctx):
    await ctx.handle.signal("cancel")


async def _block_until_cancelled(ctx: Ctx):
    ctx.started.set()
    for _ in range(300):
        activity.heartbeat()
        await asyncio.sleep(0.1)


async def _cancel_workflow_when_started(ctx: Ctx):
    async def go():
        await ctx.started.wait()
        await ctx.handle.cancel()

    ctx.bg = asyncio.ensure_future(go())


# ---- AgentFixWorkflow -------------------------------------------------------------------------

AF = ("simulate.temporal.workflows.agent_fix_workflow", "AgentFixWorkflow")
AF_IN = [{"fix_run_id": "fix-0001"}]
RUN = AgentFixLaunch(observation="running", command_id="cmd-1")
SBX_FAIL = fail("SandboxProviderUnavailableError", True)

# Held back by caps, then runs; engine dies once; relaunch; ends. Covers queue pause, watch tick, relaunch pause.
AF_FULL = make_case(
    "agent-fix-relaunch-ended",
    AF,
    AF_IN,
    {
        "launch_agent_fix_sandbox": [
            AgentFixLaunch(observation="waiting"),
            RUN,
            RUN,
        ],
        "watch_agent_fix_engine": [
            AgentFixWatch(observation="running"),
            AgentFixWatch(observation="engine_gone"),
            AgentFixWatch(observation="ended"),
        ],
        "release_agent_fix_sandbox": [None],
        "close_agent_fix_run": [None],
    },
)
# Non-retryable launch error: close(failed) then release.
AF_LAUNCH_FAIL = make_case(
    "agent-fix-launch-failed",
    AF,
    AF_IN,
    {
        "launch_agent_fix_sandbox": [SBX_FAIL],
        "release_agent_fix_sandbox": [None],
        "close_agent_fix_run": [None],
    },
)
# Watch outage (3 retried failures -> ActivityError -> 15s pause), release also fails (fail open).
AF_WATCH_OUTAGE = make_case(
    "agent-fix-watch-outage-release-fails",
    AF,
    AF_IN,
    {
        "launch_agent_fix_sandbox": [RUN],
        "watch_agent_fix_engine": [
            fail(),
            fail(),
            fail(),
            AgentFixWatch(observation="ended"),
        ],
        "release_agent_fix_sandbox": [fail("StubError", True)],
        "close_agent_fix_run": [None],
    },
)
# Launch returns ENDED directly (no engine); plain release.
AF_LAUNCH_ENDED = make_case(
    "agent-fix-launch-ended",
    AF,
    AF_IN,
    {
        "launch_agent_fix_sandbox": [AgentFixLaunch(observation="ended")],
        "release_agent_fix_sandbox": [None],
        "close_agent_fix_run": [None],
    },
)
# User stops the run: cancel signal arrives while the watch activity runs.
AF_CANCEL = make_case(
    "agent-fix-user-stop",
    AF,
    AF_IN,
    {
        "launch_agent_fix_sandbox": [RUN],
        "watch_agent_fix_engine": [
            Do(_send_cancel_signal, AgentFixWatch(observation="running"))
        ],
        "release_agent_fix_sandbox": [None],
        "close_agent_fix_run": [None],
    },
)

# ---- HostedHarnessGatewayWorkflow -------------------------------------------------------------

HH = (
    "simulate.temporal.workflows.hosted_harness_gateway_workflow",
    "HostedHarnessGatewayWorkflow",
)
HH_IN = [
    {
        "job_id": "job-0001",
        "endpoint_base_url": "https://harness.example.invalid",
        "max_infrastructure_attempts": 2,
        "initial_backoff_seconds": 2.0,
        "max_backoff_seconds": 8.0,
    }
]
ATT = HostedHarnessLaunchOutput(attempt_id="att-1")


def poll(done, state="running", retryable=False):
    return HostedHarnessPollOutput(done=done, state=state, retryable=retryable)


HH_HAPPY = make_case(
    "hosted-harness-happy",
    HH,
    HH_IN,
    {
        "launch_hosted_harness_job": [ATT],
        "poll_hosted_harness_attempt": [
            poll(False),
            poll(False),
            poll(True, "succeeded"),
        ],
    },
)
HH_LAUNCH_FAIL = make_case(
    "hosted-harness-launch-failed",
    HH,
    HH_IN,
    {
        "launch_hosted_harness_job": [fail()],
        "record_hosted_harness_launch_failure": [
            HostedHarnessLaunchRecoveryOutput(state="failed")
        ],
    },
)
# Launch response lost: recover attempt, poll outage, retryable -> backoff -> relaunch -> done.
HH_RECOVER_RETRY = make_case(
    "hosted-harness-recover-retry",
    HH,
    HH_IN,
    {
        "launch_hosted_harness_job": [fail(), ATT],
        "record_hosted_harness_launch_failure": [
            HostedHarnessLaunchRecoveryOutput(state="running", attempt_id="att-0")
        ],
        "poll_hosted_harness_attempt": [
            fail(),
            fail(),
            fail(),
            poll(False, "retry_wait", True),
            poll(False, "retry_wait", True),
            poll(True, "succeeded"),
        ],
    },
)
HH_CANCEL = make_case(
    "hosted-harness-cancel",
    HH,
    HH_IN,
    {
        "launch_hosted_harness_job": [ATT],
        "poll_hosted_harness_attempt": [Do(_send_cancel_signal, poll(False))],
        "cancel_hosted_harness_attempt": [
            poll(False, "cancelling"),
            poll(True, "cancelled"),
        ],
    },
)

# ---- SimulationRunnerWorkflow -----------------------------------------------------------------

SR = (
    "simulate.temporal.workflows.simulation_runner_workflow",
    "SimulationRunnerWorkflow",
)


def sr_in(mode="chat"):
    return [
        {
            "test_execution_id": "exec-0001",
            "run_test_id": "rt-0001",
            "org_id": "org-0001",
            "scenario_ids": ["sc-1"],
            "mode": mode,
            "call_execution_ids": ["call-1"],
        }
    ]


def built(mode="chat", run_seconds=None):
    return BuildRunnerJobOutput(
        job_id="rj-1", run_id="run-1", mode=mode, job_json="{}", run_seconds=run_seconds
    )


def ran(phase="completed", sub="submitted"):
    return RunHostedJobOutput(
        phase=phase,
        return_code=0,
        report_hash="h-1",
        submission_status=sub,
        detail=None if phase == "completed" else "stub detail",
    )


SR_CHAT = make_case(
    "sim-runner-chat-completed",
    SR,
    sr_in(),
    {
        "build_runner_job": [built()],
        "run_hosted_sdk_job": [ran()],
        "finalize_hosted_execution": ["ok"],
    },
)
SR_VOICE_FAILED = make_case(
    "sim-runner-voice-upload-failed",
    SR,
    sr_in("voice"),
    {
        "build_runner_job": [built("voice", 300)],
        "run_hosted_sdk_job": [ran("completed", "failed")],
        "finalize_hosted_execution": ["ok"],
    },
)
SR_NO_BUDGET = make_case(
    "sim-runner-voice-no-budget",
    SR,
    sr_in("voice"),
    {
        "build_runner_job": [built("voice", None)],
        "run_hosted_sdk_job": [ran("failed", None)],
        "finalize_hosted_execution": ["ok"],
    },
)
SR_BUILD_FAIL = make_case(
    "sim-runner-build-failed",
    SR,
    sr_in(),
    {
        "build_runner_job": [fail("StubError", True)],
        "finalize_hosted_execution": ["ok"],
    },
)
SR_SDK_FAIL_FINALIZE_FAIL = make_case(
    "sim-runner-sdk-and-finalize-failed",
    SR,
    sr_in(),
    {
        "build_runner_job": [built()],
        "run_hosted_sdk_job": [fail("StubError", True)],
        "finalize_hosted_execution": [fail("StubError", True)],
    },
)
SR_CANCEL = make_case(
    "sim-runner-cancelled",
    SR,
    sr_in(),
    {
        "build_runner_job": [built()],
        "run_hosted_sdk_job": [Do(_block_until_cancelled, ran())],
        "finalize_hosted_execution": ["ok"],
    },
    extra=_cancel_workflow_when_started,
)

CASES = [
    AF_FULL,
    AF_LAUNCH_FAIL,
    AF_WATCH_OUTAGE,
    AF_LAUNCH_ENDED,
    AF_CANCEL,
    HH_HAPPY,
    HH_LAUNCH_FAIL,
    HH_RECOVER_RETRY,
    HH_CANCEL,
    SR_CHAT,
    SR_VOICE_FAILED,
    SR_NO_BUDGET,
    SR_BUILD_FAIL,
    SR_SDK_FAIL_FINALIZE_FAIL,
    SR_CANCEL,
]
