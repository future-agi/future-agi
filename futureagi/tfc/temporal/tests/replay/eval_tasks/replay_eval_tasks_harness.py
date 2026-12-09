"""Record/replay helpers for the eval-task workflows (test-only code).

Recording drives the real ``HistoricalEvalTaskWorkflow`` and
``ContinuousEvalTaskWorkflow`` classes against a local Temporal test server with
deterministic stub activities registered under the production activity names, and
saves each execution's history as JSON. Replaying loads those files into
``temporalio.worker.Replayer`` with the current workflow classes.

The histories are recorded on temporalio 1.21.1 (see ``manifest.json``) and must
replay on the locked SDK. Only synthetic ids are used.

Pre-patch histories: the repo snapshot carries no history to check an older
workflow module out of, so a "legacy" recording forces the named
``workflow.patched`` ids to return False without recording a marker. That is
exactly what the pre-patch code did at those sites (it had no such call), so the
recorded command sequence is the pre-patch one.
"""

# ruff: noqa: C408

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from datetime import timedelta
from pathlib import Path

from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy  # noqa: F401  (kept for scenario authors)
from temporalio.exceptions import ApplicationError
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from tfc.temporal.eval_tasks import get_workflows
from tfc.temporal.eval_tasks.types import ContinuousDrainState, EvalTaskWorkflowInput
from tfc.temporal.eval_tasks.workflows import (
    ContinuousEvalTaskWorkflow,
    HistoricalEvalTaskWorkflow,
)

HERE = Path(__file__).parent
HISTORIES_DIR = HERE / "histories"
MANIFEST = HISTORIES_DIR / "manifest.json"
TASK_QUEUE = "replay-eval-tasks"
NAMESPACE = "default"

P_LOST = "eval-entry-lost-worker-requeue-v1"
P_DURABLE_LOST = "eval-entry-durable-lost-worker-requeue-v1"
P_BUDGET = "continuous-eval-reconcile-budget-deferral-v1"
P_FINALIZE_WAIT = "historical-eval-finalize-wait-v1"
P_WAITING = "historical-eval-waiting-entry-sleep-v1"
P_IDLE_REAP = "continuous-eval-idle-reap-v1"
ALL_PATCHES = [
    P_LOST,
    P_DURABLE_LOST,
    P_BUDGET,
    P_FINALIZE_WAIT,
    P_WAITING,
    P_IDLE_REAP,
]

LABELS = {
    "org_id": "org-synthetic-1",
    "project_id": "project-synthetic-1",
    "run_type": "historical",
    "task_name": "synthetic task",
    "project_name": "synthetic project",
    "org_name": "synthetic org",
    "config_summary": "1 eval",
}


class Stub:
    """Scripted behaviour for the stub activities of one scenario."""

    def __init__(self, **cfg):
        self.claims = list(cfg.get("claims", [[]]))
        self.finalize = list(cfg.get("finalize", [{"finalized": True}]))
        self.states = list(cfg.get("states", [{"active": True}]))
        self.reconcile = list(cfg.get("reconcile", []))  # per call: None | exc kind
        self.run_entry = cfg.get("run_entry", {})  # entry id -> behaviour
        self.calls = []

    @staticmethod
    def _next(script):
        return script.pop(0) if len(script) > 1 else script[0]

    def make_activities(self):
        stub = self

        @activity.defn(name="get_workflow_labels_activity")
        async def labels(_inp) -> dict:
            return dict(LABELS)

        @activity.defn(name="set_eval_task_status_activity")
        async def set_status(inp) -> dict:
            return {"task_id": inp["task_id"], "changed": True, "status": inp["status"]}

        @activity.defn(name="reconcile_eval_task_activity")
        async def reconcile(inp) -> dict:
            kind = stub.reconcile.pop(0) if stub.reconcile else None
            if kind == "budget":
                raise ApplicationError(
                    "read budget exceeded", type="EvalTaskReadBudgetExceeded"
                )
            if kind == "fatal":
                raise ApplicationError("reconcile failed", non_retryable=True)
            return {
                "task_id": inp["task_id"],
                "created": 0,
                "requeued": 0,
                "dropped": 0,
            }

        @activity.defn(name="reap_stale_running_activity")
        async def reap(_inp) -> dict:
            return {"requeued": 0, "failed": 0}

        @activity.defn(name="get_eval_task_state_activity")
        async def state(inp) -> dict:
            s = dict(stub._next(stub.states))
            s.setdefault("status", "running" if s["active"] else "paused")
            s.setdefault("has_undrained_work", False)
            s["task_id"] = inp["task_id"]
            return s

        @activity.defn(name="claim_eval_batch_activity")
        async def claim(_inp) -> dict:
            return {"entry_ids": list(stub._next(stub.claims))}

        @activity.defn(name="finalize_eval_task_activity")
        async def finalize(inp) -> dict:
            f = dict(stub._next(stub.finalize))
            f.setdefault("task_id", inp["task_id"])
            f.setdefault("status", "completed" if f["finalized"] else "running")
            return f

        @activity.defn(name="run_eval_entry_activity")
        async def run_entry(inp) -> dict:
            eid = inp["entry_id"]
            how = stub.run_entry.get(eid, "ok")
            if how == "fatal":
                raise ApplicationError("eval engine fault", non_retryable=True)
            if how == "silent":
                # Never heartbeats: the server ends the attempt on heartbeat timeout.
                await asyncio.sleep(2.5)
            if how == "slow":
                await asyncio.sleep(1.0)
            return {"entry_id": eid, "status": "completed"}

        @activity.defn(name="fail_eval_entry_activity")
        async def fail_entry(inp) -> dict:
            return {"entry_id": inp["entry_id"], "status": "errored"}

        @activity.defn(name="requeue_lost_eval_entry_activity")
        async def requeue_lost(inp) -> dict:
            return {"entry_id": inp["entry_id"], "status": "pending"}

        @activity.defn(name="requeue_eval_entries_activity")
        async def requeue(inp) -> dict:
            return {"requeued": len(inp["entry_ids"])}

        return [
            labels, set_status, reconcile, reap, state, claim, finalize,
            run_entry, fail_entry, requeue_lost, requeue,
        ]  # fmt: skip


def _hist(**kw):
    return EvalTaskWorkflowInput(task_id="task-synthetic-1", **kw)


def _cont(**kw):
    return ContinuousDrainState(
        task_id="task-synthetic-1", poll_interval_seconds=1, **kw
    )


E1, E2, E3 = "entry-synthetic-1", "entry-synthetic-2", "entry-synthetic-3"
ACTIVE = {"active": True}
INACTIVE = {"active": False, "status": "paused"}

# name -> scenario. ``drive``: optional action while running ("wake": signal
# request_recheck whenever the phase query says "sleeping"; "pause": send the pause
# signal right after start). ``disabled``: patch ids forced False (pre-patch path)
# in a legacy recording of the same scenario, as {suffix: [ids]}.
SCENARIOS = {
    "historical_drain_complete": dict(
        wf=HistoricalEvalTaskWorkflow,
        arg=_hist(batch_size=2),
        stub=dict(claims=[[E1, E2], [E3], []], finalize=[{"finalized": True}]),
        sites=[],
    ),
    "historical_continue_as_new": dict(
        wf=HistoricalEvalTaskWorkflow,
        arg=_hist(batch_size=1, continue_as_new_after_batches=1),
        stub=dict(claims=[[E1], [E2], []], finalize=[{"finalized": True}]),
        chain=True,
        sites=[],
    ),
    "historical_pause_mid_batch": dict(
        wf=HistoricalEvalTaskWorkflow,
        arg=_hist(batch_size=3, max_concurrent=1),
        stub=dict(
            claims=[[E1, E2, E3], []],
            states=[ACTIVE, INACTIVE],
            run_entry={E1: "slow"},
        ),
        drive="pause",
        sites=[],
    ),
    "historical_entry_failure": dict(
        wf=HistoricalEvalTaskWorkflow,
        arg=_hist(batch_size=2),
        stub=dict(claims=[[E1, E2], []], run_entry={E1: "fatal"}),
        sites=[],
    ),
    "historical_reconcile_failure": dict(
        wf=HistoricalEvalTaskWorkflow,
        arg=_hist(),
        stub=dict(reconcile=["fatal"]),
        expect_failure=True,
        sites=[],
    ),
    "historical_waiting_entry_sleep": dict(
        wf=HistoricalEvalTaskWorkflow,
        arg=_hist(),
        stub=dict(
            claims=[[], []],
            finalize=[{"finalized": False, "wait_seconds": 1}, {"finalized": True}],
        ),
        drive="wake",
        sites=[P_WAITING],
        legacy={"pre_waiting_sleep": [P_WAITING]},
    ),
    "historical_finalize_wait": dict(
        wf=HistoricalEvalTaskWorkflow,
        arg=_hist(),
        stub=dict(
            claims=[[], []],
            finalize=[{"finalized": False}, {"finalized": True}],
        ),
        drive="wake",
        sites=[P_FINALIZE_WAIT],
        legacy={"pre_finalize_wait": [P_FINALIZE_WAIT, P_WAITING]},
        legacy_expect_failure=True,
    ),
    "historical_lost_worker": dict(
        wf=HistoricalEvalTaskWorkflow,
        arg=_hist(batch_size=1, heartbeat_s=1),
        stub=dict(claims=[[E1], []], run_entry={E1: "silent"}),
        sites=[P_LOST, P_DURABLE_LOST],
        legacy={
            "pre_durable_requeue": [P_DURABLE_LOST],
            "pre_lost_requeue": [P_LOST, P_DURABLE_LOST],
        },
    ),
    "historical_cancel_while_sleeping": dict(
        wf=HistoricalEvalTaskWorkflow,
        arg=_hist(),
        stub=dict(claims=[[]], finalize=[{"finalized": False}]),
        drive="cancel_sleeping",
        expect_failure=True,
        sites=[P_FINALIZE_WAIT],
    ),
    "historical_cancel_in_activity": dict(
        wf=HistoricalEvalTaskWorkflow,
        arg=_hist(batch_size=1),
        stub=dict(claims=[[E1], []], run_entry={E1: "slow"}),
        drive="cancel_soon",
        expect_failure=True,
        sites=[],
    ),
    "continuous_cancel_while_sleeping": dict(
        wf=ContinuousEvalTaskWorkflow,
        arg=ContinuousDrainState(task_id="task-synthetic-1", poll_interval_seconds=600),
        stub=dict(claims=[[]]),
        drive="cancel_sleeping",
        expect_failure=True,
        sites=[],
    ),
    "continuous_idle_poll": dict(
        wf=ContinuousEvalTaskWorkflow,
        arg=_cont(batch_size=2),
        stub=dict(claims=[[]], states=[ACTIVE, ACTIVE, INACTIVE]),
        sites=[],
    ),
    "continuous_drain_and_continue_as_new": dict(
        wf=ContinuousEvalTaskWorkflow,
        arg=_cont(batch_size=1, continue_as_new_after_batches=1),
        stub=dict(claims=[[E1], []], states=[ACTIVE, ACTIVE, INACTIVE]),
        chain=True,
        sites=[],
    ),
    "continuous_pause_signal": dict(
        wf=ContinuousEvalTaskWorkflow,
        arg=_cont(batch_size=2),
        stub=dict(claims=[[]], states=[ACTIVE, ACTIVE, INACTIVE]),
        drive="pause",
        sites=[],
    ),
    "continuous_idle_reap": dict(
        wf=ContinuousEvalTaskWorkflow,
        arg=_cont(batch_size=2),
        stub=dict(
            claims=[[]],
            states=[
                {"active": True, "has_undrained_work": True},
                {"active": True, "has_undrained_work": True},
                INACTIVE,
            ],
        ),
        sites=[P_IDLE_REAP],
        legacy={"pre_idle_reap": [P_IDLE_REAP]},
    ),
    "continuous_reconcile_budget_deferral": dict(
        wf=ContinuousEvalTaskWorkflow,
        arg=_cont(batch_size=2),
        stub=dict(
            reconcile=["budget"] * 5,
            claims=[[]],
            states=[ACTIVE, ACTIVE, ACTIVE, INACTIVE],
        ),
        sites=[P_BUDGET],
        legacy={"pre_budget_deferral": [P_BUDGET]},
        legacy_expect_failure=True,
    ),
    "continuous_reconcile_failure": dict(
        wf=ContinuousEvalTaskWorkflow,
        arg=_cont(),
        stub=dict(reconcile=["fatal"]),
        expect_failure=True,
        sites=[],
    ),
}


async def _start_env():
    from temporalio.testing import WorkflowEnvironment

    from tfc.temporal.eval_tasks.registration import register_search_attributes

    env = await WorkflowEnvironment.start_local()
    await register_search_attributes(env.client, NAMESPACE)
    return env


async def _record_one(client: Client, name: str, sc: dict, disabled: list[str]):
    """Run one scenario; return {file-suffix: (run_id, history)} for its runs."""
    stub = Stub(**sc["stub"])
    wf_id = f"replay-eval-{name}-{uuid.uuid4().hex[:8]}"
    real_patched = workflow.patched

    def patched(pid: str) -> bool:
        return False if pid in disabled else real_patched(pid)

    workflow.patched = patched
    try:
        async with Worker(
            client,
            task_queue=TASK_QUEUE,
            workflows=get_workflows(),
            activities=stub.make_activities(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await client.start_workflow(
                sc["wf"].run,
                sc["arg"],
                id=wf_id,
                task_queue=TASK_QUEUE,
                execution_timeout=timedelta(minutes=5),
            )
            first_run = handle.result_run_id
            driver = asyncio.ensure_future(_drive(handle, sc.get("drive")))
            try:
                await handle.result(follow_runs=True)
                failed = False
            except Exception:
                failed = True
            driver.cancel()
            expect = (
                sc.get("legacy_expect_failure")
                if disabled
                else sc.get("expect_failure")
            )
            if bool(expect) != failed:
                raise AssertionError(
                    f"{name} {disabled}: failed={failed} expected={bool(expect)}"
                )
            out = {}
            first = client.get_workflow_handle(wf_id, run_id=first_run)
            out["run1"] = (wf_id, await first.fetch_history())
            if sc.get("chain"):
                last = client.get_workflow_handle(wf_id)  # latest run
                hist = await last.fetch_history()
                desc = await last.describe()
                if desc.run_id != first_run:
                    out["last"] = (wf_id, hist)
            return out
    finally:
        workflow.patched = real_patched


async def _drive(handle, how):
    if how == "pause":
        await asyncio.sleep(0.3)
        await handle.signal("pause")
    elif how == "cancel_soon":
        await asyncio.sleep(0.3)
        await handle.cancel()
    elif how == "cancel_sleeping":
        while True:
            await asyncio.sleep(0.3)
            if await handle.query("phase") == "sleeping":
                await handle.cancel()
                return
    elif how == "wake":
        while True:
            await asyncio.sleep(0.3)
            try:
                if await handle.query("phase") == "sleeping":
                    await handle.signal("request_recheck")
            except Exception:  # noqa: BLE001 - workflow may have just closed
                return


async def record_all(out_dir: Path, sdk_version: str) -> list[dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    env = await _start_env()
    manifest = []
    try:
        for name, sc in SCENARIOS.items():
            variants = [("current", [])] + [
                (suffix, ids) for suffix, ids in sc.get("legacy", {}).items()
            ]
            for variant, disabled in variants:
                runs = await _record_one(env.client, name, sc, disabled)
                for run_key, (wf_id, hist) in runs.items():
                    fname = f"{name}.{variant}.{run_key}.json"
                    (out_dir / fname).write_text(hist.to_json() + "\n")
                    manifest.append(
                        {
                            "file": fname,
                            "workflow_id": wf_id,
                            "workflow_type": sc["wf"].__name__,
                            "scenario": name,
                            "variant": variant,
                            "path": "post-patch" if not disabled else "pre-patch",
                            "patches_disabled": disabled,
                            "patch_sites": sc["sites"],
                            "run": run_key,
                            "recorded_with_temporalio": sdk_version,
                        }
                    )
    finally:
        await env.shutdown()
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    return manifest


def load_manifest() -> list[dict]:
    return json.loads(MANIFEST.read_text())


def load_history(entry: dict):
    from temporalio.client import WorkflowHistory

    return WorkflowHistory.from_json(
        entry["workflow_id"], (HISTORIES_DIR / entry["file"]).read_text()
    )


def make_replayer() -> Replayer:
    # Production workers (start_temporal_worker, embedded) run unsandboxed, so the
    # replay does too.
    return Replayer(
        workflows=get_workflows(), workflow_runner=UnsandboxedWorkflowRunner()
    )


def marker_patch_ids(entry: dict) -> set[str]:
    """Patch ids recorded as ``core_patch`` markers in a stored history."""
    out = set()
    events = json.loads((HISTORIES_DIR / entry["file"]).read_text())["events"]
    for e in events:
        attrs = e.get("markerRecordedEventAttributes")
        if not attrs or attrs["markerName"] != "core_patch":
            continue
        for p in attrs["details"]["patch-data"]["payloads"]:
            out.add(json.loads(base64.b64decode(p["data"]))["id"])
    return out
