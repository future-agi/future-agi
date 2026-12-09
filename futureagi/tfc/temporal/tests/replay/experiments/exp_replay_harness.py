"""Record and replay harness for the experiment workflows (test-only code).

Recording (run once per SDK version, histories are committed):

    DJANGO_SETTINGS_MODULE=tfc.settings.test PYTHONPATH=<futureagi> \\
        <venv>/bin/python exp_replay_harness.py record <out_dir>

Every workflow runs against a real Temporal test server with deterministic stub
activities (one dynamic activity answering by activity name, canned results
only, synthetic ids only). Each scenario saves the history of the workflow it
starts and of every child workflow it started.

"pre-patch" histories: the repository has a single squashed commit, so the
parent of the commit that added a patch cannot be checked out. A pre-patch
history is recorded by running the CURRENT workflow code with
``workflow.patched(<id>)`` answering False for the listed ids and writing no
marker, which is exactly what code without that call does. Everything else in
the module is the current code.
"""

import asyncio
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import RawValue
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

HERE = Path(__file__).resolve().parent
HISTORY_DIR = HERE / "histories"
QUEUE = "replay-exp-queue"

# Patch ids of the experiments workflows (git grep 'workflow.patched(').
P_CONTROL = "cooperative-run-control-v1"
P_CARRIED = "carried-variant-status-v1"
P_HTTP = "http-experiment-sources-v1"
P_ACK = "http-admission-ack-v1"
P_MIXED = "edit-rerun-scores-unchanged-variants-v1"
P_CHILD_ID = "legacy-rerun-parent-child-id-v1"
ALL_PATCHES = frozenset({P_CONTROL, P_CARRIED, P_HTTP, P_ACK, P_MIXED, P_CHILD_ID})


def workflow_classes():
    from tfc.temporal.experiments.workflows import (
        ProcessAgentWorkflow,
        ProcessHttpSourceWorkflow,
        ProcessPromptV2Workflow,
        ProcessPromptWorkflow,
        RerunCellsV2Workflow,
        RunExperimentV2Workflow,
        RunExperimentWorkflow,
    )

    return [
        RunExperimentWorkflow,
        ProcessPromptWorkflow,
        RunExperimentV2Workflow,
        ProcessPromptV2Workflow,
        ProcessAgentWorkflow,
        ProcessHttpSourceWorkflow,
        RerunCellsV2Workflow,
    ]


# --------------------------------------------------------------------------
# Stub activities and the stub graph child
# --------------------------------------------------------------------------


@workflow.defn(name="GraphExecutionWorkflow")
class StubGraphExecutionWorkflow:
    """Stands in for the agent-playground graph child (a name-only child)."""

    @workflow.run
    async def run(self, data: dict) -> dict:
        failing = "fail" in str(data.get("graph_execution_id", ""))
        return {"status": "FAILED" if failing else "SUCCESS"}


@dataclass
class Ctx:
    """Per-scenario state shared by the stub activities and the driver."""

    calls: list = field(default_factory=list)
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    stopped_persisted: asyncio.Event = field(default_factory=asyncio.Event)
    counters: dict = field(default_factory=dict)

    def count(self, key):
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]


ROWS = ["row-0001", "row-0002", "row-0003"]


def default_result(ctx: Ctx, name: str, arg: Any) -> Any:
    """Canned answer per activity name; scenarios override through `over`."""
    d = arg if isinstance(arg, dict) else {}
    if name == "setup_prompt_v2_activity":
        cfg = d.get("experiment_prompt_config_id", "epc")
        return {
            "status": "READY",
            "column_id": f"col-{cfg}",
            "experiment_dataset_id": f"edt-{cfg}",
            "row_ids": ROWS,
            "messages": [],
            "model_name": "stub-model",
            "model_config": {},
            "output_format": None,
            "run_prompt_config": None,
        }
    if name == "setup_agent_activity":
        cfg = d.get("experiment_agent_config_id", "eac")
        return {
            "status": "READY",
            "experiment_dataset_id": f"edt-{cfg}",
            "graph_version_id": "graph-version-0001",
            "node_column_mapping": {"node-a": f"col-{cfg}-a", "node-b": f"col-{cfg}-b"},
            "terminal_column_ids": [f"col-{cfg}-b"],
            "row_ids": ROWS,
        }
    if name == "prepare_agent_row_activity":
        return {
            "status": "READY",
            "graph_execution_id": f"ge-{d.get('row_id', 'row')}",
            "input_payload": {},
        }
    if name == "create_error_agent_cells_activity":
        return {"status": "SUCCESS", "cells_created": 2, "row_status": "FAILED"}
    if name == "process_prompt_activity":
        return {
            "status": "READY",
            "column_id": "col-v1",
            "experiment_dataset_id": "edt-v1",
            "row_ids": ROWS,
            "messages": [],
            "model_name": "stub-model",
            "model_config": {},
        }
    if name == "get_eval_templates_activity":
        return {"eval_template_ids": ["eval-0001", "eval-0002"]}
    if name == "setup_experiment_activity":
        return {
            "status": "READY",
            "dataset_id": "dataset-0001",
            "prompt_configs": [],
            "agent_configs": [],
            "eval_template_ids": [],
            "http_sources": [],
        }
    if name == "mark_experiment_running_activity":
        return {
            "status": "READY",
            "dataset_id": "dataset-0001",
            "prompt_configs": [],
            "agent_configs": [],
            "eval_template_ids": [],
        }
    if name == "analyze_dependencies_activity":
        ids = d.get("eval_template_ids", [])
        return {"independent_eval_ids": ids[:1], "dependent_eval_ids": ids[1:]}
    if name in (
        "resolve_edt_columns_activity",
        "resolve_edt_columns_excluding_activity",
    ):
        return {"edt_column_ids": ["col-edt-1", "col-edt-2"], "row_ids": ROWS}
    if name == "setup_http_source_activity":
        return {"column_id": "col-http", "dataset_id": "dataset-0001", "row_ids": ROWS}
    if name in (
        "process_http_row_activity",
        "settle_voice_row_activity",
        "settle_http_row_activity",
    ):
        return {"status": "COMPLETED"}
    if name in (
        "process_row_activity",
        "process_batch_template_eval_activity",
        "run_base_evaluation_activity",
        "check_column_status_activity",
        "check_experiment_dataset_status_activity",
        "check_experiment_status_activity",
        "create_error_eval_cells_activity",
        "finish_http_source_activity",
    ):
        return {"status": "COMPLETED"}
    # cleanup/bind/persist/stop/mark-failed and anything else: a bare ack.
    return {"status": "OK"}


Over = Callable[[Ctx, str, Any], Any]
_UNSET = object()


def make_stub(ctx: Ctx, over: Over | None):
    @activity.defn(dynamic=True)
    async def stub(args: Sequence[RawValue]) -> Any:
        name = activity.info().activity_type
        decoded = activity.payload_converter().from_payloads([a.payload for a in args])
        arg = decoded[0] if decoded else None
        ctx.calls.append(name)
        if over is not None:
            got = over(ctx, name, arg)
            if asyncio.iscoroutine(got):
                got = await got
            if got is not _UNSET:
                return got
        return default_result(ctx, name, arg)

    return stub


# --------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------


@dataclass
class Scenario:
    name: str
    wf: str  # workflow class name
    make_input: Callable[[], Any]
    over: Over | None = None
    neutral: frozenset = frozenset()  # patch ids answered False (pre-patch)
    skipping: bool = False  # needs the time-skipping server (timers)
    memo: dict | None = None
    driver: Callable | None = None  # async (handle, ctx) run before result()
    expect_failure: bool = False
    patches: tuple = ()  # patch ids this scenario exercises (documentation)
    note: str = ""


def _types():
    from tfc.temporal.experiments import types

    return types


def _prompt_v1_input():
    t = _types()
    return t.ProcessPromptWorkflowInput(
        experiment_id="exp-v1-0001",
        dataset_id="dataset-0001",
        prompt_config={"name": "prompt-1"},
        model="stub-model",
        max_concurrent_rows=2,
        task_queue=QUEUE,
    )


def _exp_v1_input():
    t = _types()
    return t.RunExperimentInput(
        experiment_id="exp-v1-0002", max_concurrent_rows=2, task_queue=QUEUE
    )


def _over_exp_v1(ctx, name, arg):
    if name == "setup_experiment_activity":
        return {
            "status": "READY",
            "dataset_id": "dataset-0001",
            "prompt_configs": [
                {
                    "name": "prompt-1",
                    "model": ["stub-model-a", {"name": "stub-model-b"}],
                }
            ],
            "eval_template_ids": ["eval-0001"],
        }
    return _UNSET


def _over_exp_v1_failed(ctx, name, arg):
    if name == "setup_experiment_activity":
        return {"status": "FAILED"}
    return _UNSET


def _over_prompt_v1(ctx, name, arg):
    if name == "process_row_activity" and arg.get("row_id") == "row-0003":
        return {"status": "FAILED"}
    return _UNSET


def pv2_input(native=None, evals=("eval-0001", "eval-0002"), **kw):
    t = _types()
    return t.ProcessPromptV2WorkflowInput(
        experiment_id="exp-v2-0001",
        dataset_id="dataset-0001",
        experiment_prompt_config_id="epc-0001",
        eval_template_ids=list(evals),
        max_concurrent_rows=2,
        task_queue=QUEUE,
        native_context=native,
        **kw,
    )


def pv2_rows_over(ctx, name, arg):
    if name == "process_row_activity" and arg.get("row_id") == "row-0003":
        return {"status": "FAILED"}
    return _UNSET


def pv2_zero_rows_over(ctx, name, arg):
    if name == "setup_prompt_v2_activity":
        return {
            "status": "READY",
            "column_id": "col-epc-0001",
            "experiment_dataset_id": "edt-epc-0001",
            "row_ids": [],
        }
    return _UNSET


def pv2_setup_failed_over(ctx, name, arg):
    if name == "setup_prompt_v2_activity":
        return {"status": "FAILED", "column_id": "col-epc-0001"}
    return _UNSET


async def pv2_stop_driver(handle, ctx):
    await asyncio.wait_for(ctx.entered.wait(), 60)
    await handle.signal("set_run_stopped", True)
    ctx.release.set()
    await asyncio.wait_for(ctx.stopped_persisted.wait(), 60)
    await handle.signal("set_run_stopped", False)


async def pv2_stop_over(ctx, name, arg):
    if name == "process_row_activity" and arg.get("row_id") == "row-0001":
        ctx.entered.set()
        await ctx.release.wait()
    if (
        name == "persist_experiment_run_state_activity"
        and arg.get("phase") == "STOPPED"
    ):
        ctx.stopped_persisted.set()
    return _UNSET


def agent_input(native=None, evals=("eval-0001",), **kw):
    t = _types()
    return t.ProcessAgentWorkflowInput(
        experiment_id="exp-v2-0002",
        dataset_id="dataset-0001",
        experiment_agent_config_id="eac-0001",
        eval_template_ids=list(evals),
        max_concurrent_rows=2,
        task_queue=QUEUE,
        native_context=native,
        **kw,
    )


def agent_over(ctx, name, arg):
    if name == "prepare_agent_row_activity" and arg.get("row_id") == "row-0003":
        return {
            "status": "READY",
            "graph_execution_id": "ge-fail-row-0003",
            "input_payload": {},
        }
    return _UNSET


def agent_terminal_over(ctx, name, arg):
    if name == "setup_agent_activity":
        return {
            "status": "TERMINAL",
            "row_ids": [],
            "terminal_completed_rows": 0,
            "experiment_dataset_id": "edt-eac-0001",
        }
    return _UNSET


def agent_terminal_rows_over(ctx, name, arg):
    if name == "setup_agent_activity":
        return {
            "status": "TERMINAL",
            "row_ids": ROWS,
            "terminal_completed_rows": 2,
            "experiment_dataset_id": "edt-eac-0001",
        }
    return _UNSET


def agent_prepare_terminal_over(ctx, name, arg):
    if name == "prepare_agent_row_activity":
        row = arg.get("row_id")
        if row == "row-0001":
            return {"status": "TERMINAL"}
        if row == "row-0002":
            return {"status": "TERMINAL", "error": "sealed-error"}
        return {"status": "BLOCKED"}
    return _UNSET


def v2_input(**kw):
    t = _types()
    kw.setdefault("max_concurrent_rows", 2)
    return t.RunExperimentInput(experiment_id="exp-v2-0003", task_queue=QUEUE, **kw)


def v2_setup_over(
    prompts=("epc-aaaaaaaa", "epc-bbbbbbbb"),
    agents=("eac-aaaaaaaa",),
    evals=("eval-0001", "eval-0002", "eval-0003"),
    http=(),
    base=True,
    extra=None,
):
    def over(ctx, name, arg):
        if name in ("setup_experiment_activity", "mark_experiment_running_activity"):
            if isinstance(arg, dict) and arg.get("admission_only"):
                if extra and "admission" in extra:
                    return extra["admission"](ctx)
                return {"status": "READY"}
            return {
                "status": "READY",
                "dataset_id": "dataset-0001",
                "prompt_configs": list(prompts),
                "agent_configs": list(agents),
                "eval_template_ids": list(evals),
                "http_sources": list(http),
                "has_base_column": base,
            }
        if extra and name in extra:
            return extra[name](ctx, arg)
        return _UNSET

    return over


def v2_failed_over(ctx, name, arg):
    if name == "setup_experiment_activity":
        return {"status": "FAILED"}
    return _UNSET


async def v2_cancel_driver(handle, ctx):
    await asyncio.wait_for(ctx.entered.wait(), 60)
    await handle.cancel()


def v2_cancel_over(ctx, name, arg):
    base = v2_setup_over(prompts=(), agents=(), evals=("eval-0001",))
    got = base(ctx, name, arg)
    if got is not _UNSET:
        return got

    async def block():
        ctx.entered.set()
        try:
            await asyncio.sleep(3600)
        finally:
            pass

    if name == "run_base_evaluation_activity":
        return block()
    return _UNSET


async def terminate_after_failure_cleanup(handle, ctx):
    """A plain Exception fails the workflow TASK (it is retried, not terminal):
    wait for the failure handler's last activity, then terminate the run."""
    for _ in range(600):
        if any(
            c in ctx.calls
            for c in (
                "mark_experiment_failed_activity",
                "mark_http_experiment_failed_activity",
            )
        ):
            break
        await asyncio.sleep(0.1)
    await asyncio.sleep(1.0)
    await handle.terminate("recorded failure path")


def native_ctx(mode, key, **kw):
    ctx = {
        "execution_mode": mode,
        "execution_id": f"exec-{key}",
        "plan_id": f"plan-{key}",
        "plan_hash": f"hash-{key}",
        "config_id": key,
        "output_column_id": f"col-native-{key}",
        "task_kind": "prompt" if mode != "graph" else "graph",
    }
    ctx.update(kw)
    return ctx


def pending_admission(n):
    def admission(ctx):
        return {"status": "ADMISSION_PENDING" if ctx.count("poll") <= n else "READY"}

    return admission


def cancelled_admission(ctx):
    return {"status": "ADMISSION_CANCELLED"}


def rerun_input(**kw):
    t = _types()
    kw.setdefault("max_concurrent_rows", 2)
    return t.RerunCellsV2WorkflowInput(
        experiment_id="exp-v2-0004",
        dataset_id="dataset-0001",
        task_queue=QUEUE,
        **kw,
    )


def rerun_over(extra=None, mark=None, evals_dep=True):
    def over(ctx, name, arg):
        if name == "mark_experiment_running_activity" and mark is not None:
            return mark
        if name == "setup_experiment_activity" and isinstance(arg, dict):
            if extra and "admission" in extra:
                return extra["admission"](ctx)
            return {"status": "READY"}
        if extra and name in extra:
            return extra[name](ctx, arg)
        return _UNSET

    return over


def http_input(evals=("eval-0001",)):
    t = _types()
    return t.HttpSourceWorkflowInput(
        experiment_id="exp-http-0001",
        source_id="src-0001",
        admission_id="sub-0001",
        eval_template_ids=list(evals),
        max_concurrent_rows=2,
        task_queue=QUEUE,
    )


def http_rows_over(ctx, name, arg):
    if name == "process_http_row_activity":
        row = arg.get("row_id")
        if row == "row-0002":
            return {"status": "FAILED"}
        return {"status": "COMPLETED"}
    return _UNSET


def http_voice_over(ctx, name, arg):
    if name == "process_http_row_activity":
        return {"status": "RUNNING"}
    if name == "settle_voice_row_activity":
        return {"status": "RUNNING" if ctx.count("voice") <= 2 else "COMPLETED"}
    return _UNSET


def http_blocked_over(ctx, name, arg):
    if name == "process_http_row_activity":
        row = arg.get("row_id")
        return {"status": "BLOCKED"} if row != "row-0003" else {"status": "COMPLETED"}
    if name == "settle_http_row_activity":
        return {"status": "COMPLETED" if arg.get("row_id") == "row-0001" else "FAILED"}
    return _UNSET


def build_scenarios() -> list[Scenario]:
    S = Scenario
    nat_prompt = native_ctx("generated", "epc-0001")
    nat_external = native_ctx("generated", "epc-0001", task_kind="external")
    nat_graph = native_ctx("graph", "eac-0001")
    sc = [
        # ----- V1 workflows (no patch sites) -----
        S(
            "prompt_v1_rows_evals",
            "ProcessPromptWorkflow",
            _prompt_v1_input,
            _over_prompt_v1,
        ),
        S(
            "experiment_v1_two_children",
            "RunExperimentWorkflow",
            _exp_v1_input,
            _over_exp_v1,
        ),
        S(
            "experiment_v1_setup_failed",
            "RunExperimentWorkflow",
            _exp_v1_input,
            _over_exp_v1_failed,
            expect_failure=True,
            driver=terminate_after_failure_cleanup,
        ),
        # ----- ProcessPromptV2Workflow: cooperative-run-control-v1, carried-variant-status-v1 -----
        S(
            "prompt_v2_rows_evals",
            "ProcessPromptV2Workflow",
            lambda: pv2_input(),
            pv2_rows_over,
            patches=(P_CONTROL,),
        ),
        S(
            "prompt_v2_rows_evals__prepatch_control",
            "ProcessPromptV2Workflow",
            lambda: pv2_input(),
            pv2_rows_over,
            neutral=frozenset({P_CONTROL}),
            patches=(P_CONTROL,),
        ),
        S(
            "prompt_v2_native_rows",
            "ProcessPromptV2Workflow",
            lambda: pv2_input(native=nat_prompt),
            None,
            patches=(P_CONTROL,),
        ),
        S(
            "prompt_v2_external_native_skips_bind",
            "ProcessPromptV2Workflow",
            lambda: pv2_input(native=nat_external),
            None,
            patches=(P_CONTROL,),
        ),
        S(
            "prompt_v2_zero_rows_plain",
            "ProcessPromptV2Workflow",
            lambda: pv2_input(),
            pv2_zero_rows_over,
            patches=(P_CONTROL, P_CARRIED),
        ),
        S(
            "prompt_v2_zero_rows_carried",
            "ProcessPromptV2Workflow",
            lambda: pv2_input(native=nat_prompt),
            pv2_zero_rows_over,
            patches=(P_CONTROL, P_CARRIED),
        ),
        S(
            "prompt_v2_zero_rows_carried__prepatch_carried",
            "ProcessPromptV2Workflow",
            lambda: pv2_input(native=nat_prompt),
            pv2_zero_rows_over,
            neutral=frozenset({P_CARRIED}),
            patches=(P_CARRIED,),
        ),
        S(
            "prompt_v2_zero_rows_carried__prepatch_control_and_carried",
            "ProcessPromptV2Workflow",
            lambda: pv2_input(native=nat_prompt),
            pv2_zero_rows_over,
            neutral=frozenset({P_CONTROL, P_CARRIED}),
            patches=(P_CONTROL, P_CARRIED),
        ),
        S(
            "prompt_v2_setup_failed",
            "ProcessPromptV2Workflow",
            lambda: pv2_input(),
            pv2_setup_failed_over,
            patches=(P_CONTROL,),
        ),
        S(
            "prompt_v2_stop_then_resume",
            "ProcessPromptV2Workflow",
            lambda: pv2_input(evals=()),
            pv2_stop_over,
            driver=pv2_stop_driver,
            patches=(P_CONTROL,),
        ),
        # ----- ProcessAgentWorkflow -----
        S(
            "agent_rows_evals_failed_graph",
            "ProcessAgentWorkflow",
            lambda: agent_input(),
            agent_over,
            patches=(P_CONTROL,),
        ),
        S(
            "agent_rows_evals_failed_graph__prepatch_control",
            "ProcessAgentWorkflow",
            lambda: agent_input(),
            agent_over,
            neutral=frozenset({P_CONTROL}),
            patches=(P_CONTROL,),
        ),
        S(
            "agent_native_graph_rows",
            "ProcessAgentWorkflow",
            lambda: agent_input(native=nat_graph),
            None,
            patches=(P_CONTROL,),
        ),
        S(
            "agent_prepare_terminal_and_blocked_rows",
            "ProcessAgentWorkflow",
            lambda: agent_input(),
            agent_prepare_terminal_over,
            patches=(P_CONTROL,),
        ),
        S(
            "agent_terminal_all_carried",
            "ProcessAgentWorkflow",
            lambda: agent_input(native=nat_graph),
            agent_terminal_over,
            patches=(P_CONTROL, P_CARRIED),
        ),
        S(
            "agent_terminal_all_carried__prepatch_carried",
            "ProcessAgentWorkflow",
            lambda: agent_input(native=nat_graph),
            agent_terminal_over,
            neutral=frozenset({P_CARRIED}),
            patches=(P_CARRIED,),
        ),
        S(
            "agent_terminal_all_carried__prepatch_control_and_carried",
            "ProcessAgentWorkflow",
            lambda: agent_input(native=nat_graph),
            agent_terminal_over,
            neutral=frozenset({P_CONTROL, P_CARRIED}),
            patches=(P_CONTROL, P_CARRIED),
        ),
        S(
            "agent_terminal_with_rows",
            "ProcessAgentWorkflow",
            lambda: agent_input(native=nat_graph),
            agent_terminal_rows_over,
            patches=(P_CONTROL, P_CARRIED),
        ),
        # ----- RunExperimentV2Workflow -----
        S(
            "experiment_v2_full_run",
            "RunExperimentV2Workflow",
            lambda: v2_input(),
            v2_setup_over(),
            patches=(P_HTTP, P_CONTROL),
        ),
        S(
            "experiment_v2_full_run__prepatch_all",
            "RunExperimentV2Workflow",
            lambda: v2_input(),
            v2_setup_over(),
            neutral=ALL_PATCHES,
            patches=(P_HTTP, P_CONTROL),
        ),
        S(
            "experiment_v2_no_base_column",
            "RunExperimentV2Workflow",
            lambda: v2_input(),
            v2_setup_over(base=False),
            patches=(P_HTTP,),
        ),
        S(
            "experiment_v2_http_source_with_admission_ack",
            "RunExperimentV2Workflow",
            lambda: v2_input(),
            v2_setup_over(
                prompts=(), agents=(), evals=("eval-0001",), http=("src-0001",)
            ),
            memo={"experiment_submission_id": "sub-0001"},
            patches=(P_HTTP, P_ACK),
        ),
        S(
            "experiment_v2_http_source__prepatch_ack",
            "RunExperimentV2Workflow",
            lambda: v2_input(),
            v2_setup_over(
                prompts=(), agents=(), evals=("eval-0001",), http=("src-0001",)
            ),
            memo={"experiment_submission_id": "sub-0001"},
            neutral=frozenset({P_ACK}),
            patches=(P_HTTP, P_ACK),
        ),
        S(
            "experiment_v2_http_source__prepatch_all",
            "RunExperimentV2Workflow",
            lambda: v2_input(),
            v2_setup_over(
                prompts=("epc-aaaaaaaa",),
                agents=(),
                evals=("eval-0001",),
                http=("src-0001",),
            ),
            memo={"experiment_submission_id": "sub-0001"},
            neutral=ALL_PATCHES,
            patches=(P_HTTP, P_ACK),
        ),
        S(
            "experiment_v2_http_admission_pending_polls",
            "RunExperimentV2Workflow",
            lambda: v2_input(),
            v2_setup_over(
                prompts=(),
                agents=(),
                evals=("eval-0001",),
                http=("src-0001",),
                extra={"admission": pending_admission(2)},
            ),
            memo={"experiment_submission_id": "sub-0001"},
            skipping=True,
            patches=(P_HTTP, P_ACK),
        ),
        S(
            "experiment_v2_native_admission_pending_polls",
            "RunExperimentV2Workflow",
            lambda: v2_input(
                native_runs={"epc-aaaaaaaa": nat_prompt, "eac-aaaaaaaa": nat_graph}
            ),
            v2_setup_over(
                prompts=("epc-aaaaaaaa",),
                agents=("eac-aaaaaaaa",),
                extra={"admission": pending_admission(2)},
            ),
            skipping=True,
            patches=(P_HTTP,),
        ),
        S(
            "experiment_v2_admission_cancelled",
            "RunExperimentV2Workflow",
            lambda: v2_input(native_runs={"epc-aaaaaaaa": nat_prompt}),
            v2_setup_over(extra={"admission": cancelled_admission}),
            patches=(P_HTTP,),
        ),
        S(
            "experiment_v2_selective_prompt_only",
            "RunExperimentV2Workflow",
            lambda: v2_input(rerun_prompt_config_ids=["epc-bbbbbbbb"]),
            v2_setup_over(),
            patches=(P_HTTP,),
        ),
        S(
            "experiment_v2_selective_eval_only",
            "RunExperimentV2Workflow",
            lambda: v2_input(rerun_eval_template_ids=["eval-0001", "eval-0003"]),
            v2_setup_over(),
            patches=(P_HTTP,),
        ),
        S(
            "experiment_v2_selective_mixed_save",
            "RunExperimentV2Workflow",
            lambda: v2_input(
                rerun_prompt_config_ids=["epc-aaaaaaaa"],
                rerun_agent_config_ids=["eac-aaaaaaaa"],
                rerun_eval_template_ids=["eval-0001"],
            ),
            v2_setup_over(),
            patches=(P_HTTP, P_MIXED),
        ),
        S(
            "experiment_v2_selective_mixed_save__prepatch_mixed",
            "RunExperimentV2Workflow",
            lambda: v2_input(
                rerun_prompt_config_ids=["epc-aaaaaaaa"],
                rerun_agent_config_ids=["eac-aaaaaaaa"],
                rerun_eval_template_ids=["eval-0001"],
            ),
            v2_setup_over(),
            neutral=frozenset({P_MIXED}),
            patches=(P_MIXED,),
        ),
        S(
            "experiment_v2_column_change_with_eval_edit",
            "RunExperimentV2Workflow",
            lambda: v2_input(
                column_changed=True, rerun_eval_template_ids=["eval-0002"]
            ),
            v2_setup_over(),
            patches=(P_HTTP,),
        ),
        S(
            "experiment_v2_native_runs_all_modes",
            "RunExperimentV2Workflow",
            lambda: v2_input(
                native_runs={
                    "epc-aaaaaaaa": nat_prompt,
                    "eac-aaaaaaaa": nat_graph,
                    "epc-eval-only": native_ctx("eval_only", "epc-eval-only"),
                }
            ),
            v2_setup_over(prompts=("epc-aaaaaaaa",), agents=("eac-aaaaaaaa",)),
            patches=(P_HTTP, P_CONTROL),
        ),
        S(
            "experiment_v2_setup_failed",
            "RunExperimentV2Workflow",
            lambda: v2_input(),
            v2_failed_over,
            expect_failure=True,
            driver=terminate_after_failure_cleanup,
            patches=(P_HTTP,),
        ),
        S(
            "experiment_v2_setup_failed__prepatch_all",
            "RunExperimentV2Workflow",
            lambda: v2_input(),
            v2_failed_over,
            neutral=ALL_PATCHES,
            expect_failure=True,
            driver=terminate_after_failure_cleanup,
            patches=(P_HTTP,),
        ),
        S(
            "experiment_v2_http_setup_failed",
            "RunExperimentV2Workflow",
            lambda: v2_input(),
            v2_failed_over,
            memo={"experiment_submission_id": "sub-0001"},
            expect_failure=True,
            driver=terminate_after_failure_cleanup,
            patches=(P_HTTP, P_ACK),
        ),
        S(
            "experiment_v2_cancelled_midrun",
            "RunExperimentV2Workflow",
            lambda: v2_input(),
            v2_cancel_over,
            driver=v2_cancel_driver,
            patches=(P_HTTP,),
        ),
        # ----- RerunCellsV2Workflow -----
        S(
            "rerun_prompt_and_agent_children",
            "RerunCellsV2Workflow",
            lambda: rerun_input(
                prompt_config_ids=["epc-aaaaaaaa"],
                agent_config_ids=["eac-aaaaaaaa"],
                eval_template_ids=["eval-0001", "eval-0002"],
                row_ids=["row-0001", "row-0002"],
                failed_only=True,
            ),
            rerun_over(),
            patches=(P_CHILD_ID, P_CONTROL),
        ),
        S(
            "rerun_prompt_and_agent_children__prepatch_child_id",
            "RerunCellsV2Workflow",
            lambda: rerun_input(
                prompt_config_ids=["epc-aaaaaaaa"],
                agent_config_ids=["eac-aaaaaaaa"],
                eval_template_ids=["eval-0001", "eval-0002"],
                row_ids=["row-0001", "row-0002"],
                failed_only=True,
            ),
            rerun_over(),
            neutral=frozenset({P_CHILD_ID}),
            patches=(P_CHILD_ID,),
        ),
        S(
            "rerun_prompt_and_agent_children__prepatch_all",
            "RerunCellsV2Workflow",
            lambda: rerun_input(
                prompt_config_ids=["epc-aaaaaaaa"],
                agent_config_ids=["eac-aaaaaaaa"],
                eval_template_ids=["eval-0001", "eval-0002"],
                row_ids=["row-0001", "row-0002"],
                failed_only=True,
            ),
            rerun_over(),
            neutral=ALL_PATCHES,
            patches=(P_CHILD_ID, P_CONTROL),
        ),
        S(
            "rerun_rows_by_config_skips_empty",
            "RerunCellsV2Workflow",
            lambda: rerun_input(
                prompt_config_ids=["epc-aaaaaaaa", "epc-bbbbbbbb"],
                agent_config_ids=["eac-aaaaaaaa", "eac-bbbbbbbb"],
                row_ids_by_config={
                    "epc-aaaaaaaa": ["row-0001"],
                    "eac-bbbbbbbb": ["row-0002", "row-0003"],
                },
            ),
            rerun_over(),
            patches=(P_CHILD_ID,),
        ),
        S(
            "rerun_eval_only_edt_and_base",
            "RerunCellsV2Workflow",
            lambda: rerun_input(
                eval_only=True,
                eval_template_ids=["eval-0001", "eval-0002"],
                edt_ids=["edt-1"],
                row_ids=["row-0001", "row-0002"],
            ),
            rerun_over(),
        ),
        S(
            "rerun_base_eval_only",
            "RerunCellsV2Workflow",
            lambda: rerun_input(
                eval_only=True, base_eval_only=True, eval_template_ids=["eval-0001"]
            ),
            rerun_over(),
        ),
        S(
            "rerun_native_prompt_plan",
            "RerunCellsV2Workflow",
            lambda: rerun_input(
                prompt_config_ids=["epc-aaaaaaaa"],
                native_runs={"epc-aaaaaaaa": native_ctx("generated", "epc-aaaaaaaa")},
                eval_template_ids=["eval-0001"],
            ),
            rerun_over(),
            patches=(P_CHILD_ID, P_CONTROL),
        ),
        S(
            "rerun_native_eval_only_plan",
            "RerunCellsV2Workflow",
            lambda: rerun_input(
                eval_only=True,
                native_runs={"epc-eval-only": native_ctx("eval_only", "epc-eval-only")},
                eval_template_ids=["eval-0001", "eval-0002"],
            ),
            rerun_over(),
            patches=(P_CONTROL,),
        ),
        S(
            "rerun_native_admission_pending_polls",
            "RerunCellsV2Workflow",
            lambda: rerun_input(
                prompt_config_ids=["epc-aaaaaaaa"],
                native_runs={"epc-aaaaaaaa": native_ctx("generated", "epc-aaaaaaaa")},
            ),
            rerun_over(extra={"admission": pending_admission(2)}),
            skipping=True,
            patches=(P_CHILD_ID,),
        ),
        S(
            "rerun_native_admission_cancelled",
            "RerunCellsV2Workflow",
            lambda: rerun_input(
                prompt_config_ids=["epc-aaaaaaaa"],
                native_runs={"epc-aaaaaaaa": native_ctx("generated", "epc-aaaaaaaa")},
            ),
            rerun_over(extra={"admission": cancelled_admission}),
        ),
        S(
            "rerun_refused_after_stop",
            "RerunCellsV2Workflow",
            lambda: rerun_input(prompt_config_ids=["epc-aaaaaaaa"]),
            rerun_over(mark={"status": "CANCELLED"}),
            patches=(),
        ),
        S(
            "rerun_mark_running_failed",
            "RerunCellsV2Workflow",
            lambda: rerun_input(prompt_config_ids=["epc-aaaaaaaa"]),
            rerun_over(mark={"status": "ERROR", "error": "synthetic"}),
            expect_failure=True,
            driver=terminate_after_failure_cleanup,
        ),
        # ----- ProcessHttpSourceWorkflow -----
        S(
            "http_source_rows_completed_and_failed",
            "ProcessHttpSourceWorkflow",
            lambda: http_input(),
            http_rows_over,
        ),
        S(
            "http_source_voice_polls",
            "ProcessHttpSourceWorkflow",
            lambda: http_input(),
            http_voice_over,
            skipping=True,
        ),
        S(
            "http_source_blocked_rows_settle",
            "ProcessHttpSourceWorkflow",
            lambda: http_input(),
            http_blocked_over,
        ),
    ]
    return sc


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------


def _neutralize(ids: frozenset):
    """Make workflow.patched answer False, writing no marker, for these ids."""
    real = workflow.patched

    def fake(patch_id):
        if patch_id in ids:
            return False
        return real(patch_id)

    workflow.patched = fake
    return real


def _child_ids(history) -> list[str]:
    out = []
    for ev in history.events:
        if ev.HasField("start_child_workflow_execution_initiated_event_attributes"):
            a = ev.start_child_workflow_execution_initiated_event_attributes
            out.append(a.workflow_id)
    return out


async def _collect(client: Client, wf_id: str, seen: dict):
    handle = client.get_workflow_handle(wf_id)
    hist = await handle.fetch_history()
    if wf_id in seen:
        return
    wf_type = None
    for ev in hist.events:
        if ev.HasField("workflow_execution_started_event_attributes"):
            wf_type = ev.workflow_execution_started_event_attributes.workflow_type.name
            break
    seen[wf_id] = (wf_type, hist)
    for child in _child_ids(hist):
        await _collect(client, child, seen)


async def record_scenario(env, sc: Scenario, out: Path) -> list[str]:
    ctx = Ctx()
    stub = make_stub(ctx, sc.over)
    classes = {c.__name__: c for c in workflow_classes()}
    wf_cls = classes[sc.wf]
    real = _neutralize(sc.neutral) if sc.neutral else None
    try:
        async with Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[*classes.values(), StubGraphExecutionWorkflow],
            activities=[stub],
            workflow_runner=UnsandboxedWorkflowRunner(),
            graceful_shutdown_timeout=timedelta(seconds=0),
        ):
            wf_id = f"replay-{sc.name}"
            handle = await env.client.start_workflow(
                wf_cls.run,
                sc.make_input(),
                id=wf_id,
                task_queue=QUEUE,
                memo=sc.memo,
            )
            driver = None
            if sc.driver:
                driver = asyncio.ensure_future(sc.driver(handle, ctx))
            try:
                await asyncio.wait_for(handle.result(), 120)
                failed = False
            except Exception:
                failed = True
            if driver:
                await driver
            if failed != sc.expect_failure:
                raise RuntimeError(
                    f"{sc.name}: workflow {'failed' if failed else 'completed'} "
                    f"but expect_failure={sc.expect_failure}; calls={ctx.calls}"
                )
            seen: dict = {}
            await _collect(env.client, wf_id, seen)
    finally:
        if real is not None:
            workflow.patched = real
    names = []
    for wid, (wtype, hist) in seen.items():
        if wtype == "GraphExecutionWorkflow":
            continue
        # one file per recorded workflow; children are keyed by their own id
        fname = (
            f"{sc.name}.{wtype}.{wid.removeprefix('replay-' + sc.name)[:60] or 'root'}"
        )
        fname = (
            "".join(c if c.isalnum() or c in "._-" else "_" for c in fname) + ".json"
        )
        (out / fname).write_text(hist.to_json(), encoding="utf-8")
        names.append(fname)
    return names


async def record_all(out: Path, only: list[str] | None = None):
    out.mkdir(parents=True, exist_ok=True)
    scenarios = [s for s in build_scenarios() if not only or s.name in only]
    index = {}
    local = [s for s in scenarios if not s.skipping]
    skip = [s for s in scenarios if s.skipping]
    for batch, starter in (
        (local, WorkflowEnvironment.start_local),
        (skip, WorkflowEnvironment.start_time_skipping),
    ):
        if not batch:
            continue
        async with await starter() as env:
            for sc in batch:
                names = await record_scenario(env, sc, out)
                index[sc.name] = {
                    "workflow": sc.wf,
                    "neutral_patches": sorted(sc.neutral),
                    "patch_sites": list(sc.patches),
                    "files": names,
                }
                print(f"recorded {sc.name}: {len(names)} histories", flush=True)
    (out / "_index.json").write_text(
        json.dumps(index, indent=1, sort_keys=True), encoding="utf-8"
    )


# --------------------------------------------------------------------------
# Replay
# --------------------------------------------------------------------------


def history_files(directory: Path = HISTORY_DIR) -> list[Path]:
    return sorted(p for p in directory.glob("*.json") if not p.name.startswith("_"))


async def replay_file(path: Path):
    """Replay one history through the current workflow classes; raises on failure."""
    from temporalio.client import WorkflowHistory
    from temporalio.worker import Replayer

    replayer = Replayer(
        workflows=workflow_classes(), workflow_runner=UnsandboxedWorkflowRunner()
    )
    # Root histories were recorded under "replay-<scenario>"; the rerun workflow
    # derives child ids from its own workflow id, so replay must use the same id.
    stem = path.name.removesuffix(".json")
    wf_id = "replay-" + (stem.split(".")[0] if stem.endswith(".root") else stem)
    history = WorkflowHistory.from_json(wf_id, path.read_text(encoding="utf-8"))
    await replayer.replay_workflow(history)


if __name__ == "__main__":
    import django

    django.setup()
    cmd = sys.argv[1]
    if cmd == "record":
        only = sys.argv[3:] or None
        asyncio.run(record_all(Path(sys.argv[2]), only))
    elif cmd == "replay":
        directory = Path(sys.argv[2])
        bad = 0

        async def main():
            global bad
            files = history_files(directory)
            for f in files:
                try:
                    await replay_file(f)
                    print("ok  ", f.name)
                except Exception as e:  # noqa: BLE001
                    bad += 1
                    print("FAIL", f.name, type(e).__name__, str(e)[:200])
            print(f"{len(files)} histories, {bad} failures")

        asyncio.run(main())
        sys.exit(1 if bad else 0)
