"""Replay cases for tfc/temporal workflows (batch B): agent playground, prompt optimiser,
monthly close, dataset optimisation, evaluations, ground truth, imagine, insights, marketplace.

All activities are deterministic stubs registered under the exact names the workflows use. None of these
workflow modules contains ``workflow.patched`` so only the ``current`` variant is recorded.

The usage consumer / monthly reset workflows (``ee.cloud.temporal`` / ``ee.usage.temporal``) are not part of
this tree, so they are not covered here.
"""

from __future__ import annotations

from temporalio import activity
from temporalio.exceptions import ApplicationError

from tfc.temporal.agent_playground.types import ExecuteGraphInput, OutputSinkConfig
from tfc.temporal.agent_prompt_optimiser.types import (
    EvaluateTrialWorkflowInput,
    EvaluatorConfig,
    RunAgentPromptOptimiserWorkflowInput,
    ScenarioInput,
    SerializedEvalConfig,
    SerializedEvalTemplate,
)
from tfc.temporal.dataset_optimization.types import DatasetOptimizationWorkflowInput
from tfc.temporal.evaluations.types import (
    RunEvaluationBatchWorkflowInput,
    RunEvaluationWorkflowInput,
)
from tfc.temporal.ground_truth.types import GenerateEmbeddingsWorkflowInput
from tfc.temporal.imagine.types import ImagineAnalysisInput
from tfc.temporal.insights.types import InsightRunInput
from tfc.temporal.marketplace.types import ConsumerState
from tfc.temporal.tests.replay.other.harness import Case


async def _expect_failure(handle, env=None):
    """For workflows that legitimately fail: wait for the failure, then make the harness's own
    ``handle.result()`` a no-op so it can still fetch the (failed) history."""
    try:
        await handle.result()
    except Exception:
        pass

    async def _done():
        return None

    handle.result = _done


# =============================================================================
# agent_playground: GraphExecutionWorkflow
# =============================================================================

_G: dict[str, dict[str, str]] = {}


def _topo(deps, modules=(), **extra):
    return {"deps": deps, "modules": list(modules), **extra}


_TOPOS = {
    "v-chain": _topo({"a": [], "b": ["a"]}),
    "v-diamond": _topo({"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"]}),
    "v-module": _topo({"a": [], "m": ["a"], "z": ["m"]}, modules=["m"]),
    "v-module-badchild": _topo({"m": []}, modules=["m"], child_version="v-child-fail"),
    "v-module-setupfail": _topo({"m": []}, modules=["m"], setup_fail=True),
    "v-child": _topo({"x": []}),
    "v-child-fail": _topo({"x": []}, fail=["x"]),
    "v-fail": _topo({"a": [], "b": ["a"], "c": ["b"], "d": []}, fail=["a"]),
    "v-raise": _topo({"a": [], "b": ["a"]}, raises=["a"]),
    "v-retry": _topo({"a": [], "b": ["a"]}, retry_once=["a"]),
    "v-deadlock": _topo({"a": [], "z": ["ghost"]}),
    "v-bad-analyze": None,
    "v-bad-inject": _topo({"a": []}),
}


@activity.defn(name="analyze_graph_activity")
async def pg_analyze(inp: dict) -> dict:
    topo = _TOPOS[inp["graph_version_id"]]
    if topo is None:
        return {"status": "FAILED", "error": "graph version invalid"}
    return {
        "graph_version_id": inp["graph_version_id"],
        "node_ids": list(topo["deps"]),
        "module_node_ids": topo["modules"],
        "status": "SUCCESS",
        "topology_data": topo,
    }


@activity.defn(name="inject_inputs_activity")
async def pg_inject(inp: dict) -> dict:
    if inp["graph_version_id"] == "v-bad-inject":
        return {"status": "FAILED", "error": "missing required input"}
    _G[inp["graph_execution_id"]] = {}
    return {"status": "SUCCESS", "all_valid": True, "injected_count": 1}


@activity.defn(name="get_ready_nodes_activity")
async def pg_ready(inp: dict) -> dict:
    topo = inp["topology_data"]
    st = _G.setdefault(inp["graph_execution_id"], {})
    ready, skip, pending = [], [], []
    for node, deps in topo["deps"].items():
        if node in st:
            continue
        if any(st.get(d) in ("FAILED", "SKIPPED") for d in deps):
            skip.append([node, "upstream node failed"])
        elif all(st.get(d) == "SUCCESS" for d in deps):
            st[node] = "RUNNING"
            ready.append(node)
        else:
            pending.append(node)
    return {
        "ready_node_ids": ready,
        "skip_nodes": skip,
        "pending_node_ids": pending,
        "status": "SUCCESS",
    }


@activity.defn(name="mark_node_skipped_activity")
async def pg_skip(inp: dict) -> dict:
    _G[inp["graph_execution_id"]][inp["node_id"]] = "SKIPPED"
    return {"node_id": inp["node_id"], "status": "SKIPPED"}


@activity.defn(name="execute_node_activity")
async def pg_exec(inp: dict) -> dict:
    topo = inp["topology_data"]
    node = inp["node_id"]
    st = _G[inp["graph_execution_id"]]
    if node in topo.get("raises", []):
        st[node] = "FAILED"
        raise ApplicationError(
            "provider key missing", type="ValueError", non_retryable=True
        )
    if node in topo.get("retry_once", []) and activity.info().attempt == 1:
        raise ApplicationError("transient provider error")
    if node in topo.get("fail", []):
        st[node] = "FAILED"
        return {"node_id": node, "status": "FAILED", "error": "node failed"}
    st[node] = "SUCCESS"
    return {"node_id": node, "status": "SUCCESS", "outputs": {"out": node}}


@activity.defn(name="setup_module_execution_activity")
async def pg_setup_module(inp: dict) -> dict:
    topo = inp["topology_data"]
    st = _G[inp["parent_graph_execution_id"]]
    node = inp["module_node_id"]
    if topo.get("setup_fail"):
        st[node] = "FAILED"
        return {
            "status": "FAILED",
            "module_node_id": node,
            "error": "module setup failed",
        }
    return {
        "status": "SUCCESS",
        "module_node_id": node,
        "child_graph_execution_id": f"{inp['parent_graph_execution_id']}-child-{node}",
        "child_graph_version_id": topo.get("child_version", "v-child"),
        "input_payload": {"x": 1},
    }


@activity.defn(name="finalize_module_execution_activity")
async def pg_finalize_module(inp: dict) -> dict:
    ok = inp["child_status"] == "SUCCESS"
    _G[inp["parent_graph_execution_id"]][inp["module_node_id"]] = (
        "SUCCESS" if ok else "FAILED"
    )
    return {
        "module_node_id": inp["module_node_id"],
        "status": "SUCCESS" if ok else "FAILED",
    }


@activity.defn(name="collect_outputs_activity")
async def pg_collect(inp: dict) -> dict:
    st = _G.get(inp["graph_execution_id"], {})
    n_ok = sum(1 for v in st.values() if v == "SUCCESS")
    return {
        "graph_execution_id": inp["graph_execution_id"],
        "output_payload": {"succeeded": n_ok},
        "status": "SUCCESS",
    }


@activity.defn(name="finalize_graph_execution_activity")
async def pg_finalize(inp: dict) -> dict:
    return {"graph_execution_id": inp["graph_execution_id"], "status": inp["status"]}


@activity.defn(name="execute_native_graph_activity")
async def pg_native(inp: dict) -> dict:
    return {
        "graph_execution_id": inp["graph_execution_id"],
        "status": "SUCCESS",
        "output_payload": {"native": True},
        "error": None,
    }


_PG_ACTS = [
    pg_analyze,
    pg_inject,
    pg_ready,
    pg_skip,
    pg_exec,
    pg_setup_module,
    pg_finalize_module,
    pg_collect,
    pg_finalize,
    pg_native,
]
_PG_WF = ("tfc.temporal.agent_playground.workflows", "GraphExecutionWorkflow")


def _pg(case_id, version, **kw):
    kw.setdefault("max_concurrent_nodes", 2)
    # child module workflows run on input.task_queue: use the harness's worker queue name
    kw.setdefault("task_queue", f"q-{case_id}-current")
    return Case(
        case_id,
        _PG_WF,
        args=[
            ExecuteGraphInput(
                graph_execution_id=f"ge-{case_id}",
                graph_version_id=version,
                input_payload={"q": "hi"},
                **kw,
            )
        ],
        activities=_PG_ACTS,
    )


_SINKS = {
    "primary_output_sink": OutputSinkConfig("cell", {"column": "col-1"}),
    "output_sinks": [OutputSinkConfig("webhook", {"url": "https://example.invalid/h"})],
    "node_sink_overrides": {"b": [OutputSinkConfig("cell", {"column": "col-2"})]},
}

# =============================================================================
# agent_prompt_optimiser
# =============================================================================


@activity.defn(name="setup_run_activity")
async def apo_setup(inp: dict) -> dict:
    return {"run_id": inp["run_id"], "scenario_manifest": ["s1", "s2"]}


@activity.defn(name="run_optimization_activity")
async def apo_run(inp: dict) -> dict:
    if inp["run_id"].endswith("-boom"):
        raise ApplicationError("optimizer crashed", non_retryable=True)
    return {
        "best_prompt": "be concise",
        "best_score": 0.75,
        "trials_run": len(inp["scenario_manifest"]),
    }


@activity.defn(name="finalize_run_activity")
async def apo_finalize(inp: dict) -> dict:
    if inp["run_id"].endswith("-finalize-boom") and inp["status"] == "failed":
        raise ApplicationError("finalize unavailable", non_retryable=True)
    return {"ok": True}


@activity.defn(name="setup_run_activity")
async def apo_setup_flaky(inp: dict) -> dict:
    if activity.info().attempt == 1:
        raise ApplicationError("db blip")
    return {"run_id": inp["run_id"], "scenario_manifest": ["s1"]}


@activity.defn(name="evaluate_scenario_activity")
async def apo_eval_scenario(inp: dict) -> dict:
    sc = inp["scenario"]
    if sc["call_execution_id"].endswith("-bad"):
        raise ApplicationError("simulator failed", non_retryable=True)
    return {
        "call_execution_id": sc["call_execution_id"],
        "score": 0.5 if sc["call_execution_id"].endswith("-1") else 1.0,
        "reason": "ok",
        "transcript": "hello",
        "component_evals": {"e1": 1},
    }


def _scenarios(*ids):
    return [
        ScenarioInput(
            call_execution_id=i,
            agent_prompt="You are helpful",
            persona="curious",
            situation="asks a question",
            expected_outcome="answer",
            existing_transcript=None,
            extra={"k": 1},
        )
        for i in ids
    ]


_EVAL_CFG = EvaluatorConfig(
    eval_configs=[
        SerializedEvalConfig(
            id="ec-1",
            name="quality",
            config={"t": 1},
            mapping={"input": "transcript"},
            model="stub-model",
            eval_template=SerializedEvalTemplate(
                id="et-1", name="tmpl", type_id="LlmEvaluator", config={}, model=None
            ),
        ),
        SerializedEvalConfig(id="ec-2", name="plain"),
    ],
    issues=[{"id": "i1"}],
    organization_id="org-synthetic",
    workspace_id="ws-synthetic",
)

_APO = ("tfc.temporal.agent_prompt_optimiser.workflows", "AgentPromptOptimiserWorkflow")
_ET = ("tfc.temporal.agent_prompt_optimiser.workflows", "EvaluateTrialWorkflow")

# =============================================================================
# billing: MonthlyClosingWorkflow
# =============================================================================


@activity.defn(name="monthly_closing_activity")
async def close_ok(inp: dict) -> dict:
    return {
        "period": "2026-01",
        "closed_period": inp["period"],
        "invoices_created": 2,
        "invoices_skipped": 1,
        "errors": 0,
        "status": "COMPLETED",
    }


@activity.defn(name="monthly_closing_activity")
async def close_flaky(inp: dict) -> dict:
    if activity.info().attempt < 3:
        raise ApplicationError("upstream timeout")
    return await close_ok(inp)


# =============================================================================
# dataset_optimization
# =============================================================================


@activity.defn(name="dataset_optimization_setup_activity")
async def ds_setup(inp: dict) -> dict:
    return {"run_id": inp["run_id"], "total_trials": 3}


@activity.defn(name="dataset_optimization_run_activity")
async def ds_run(inp: dict) -> dict:
    if inp["run_id"].endswith("-boom"):
        raise ApplicationError("trial failed", non_retryable=True)
    return {"best_prompt": "p*", "best_score": 0.9, "trials_run": 3}


@activity.defn(name="dataset_optimization_finalize_activity")
async def ds_finalize(inp: dict) -> dict:
    if inp["run_id"].endswith("-boom2") and inp["status"] == "failed":
        raise ApplicationError("finalize down", non_retryable=True)
    return {"ok": True}


@activity.defn(name="dataset_optimization_run_activity")
async def ds_run_boom2(inp: dict) -> dict:
    raise ApplicationError("trial failed", non_retryable=True)


_DS = ("tfc.temporal.dataset_optimization.workflows", "DatasetOptimizationWorkflow")

# =============================================================================
# evaluations
# =============================================================================


@activity.defn(name="run_single_evaluation_activity")
async def ev_single(inp: dict) -> dict:
    eid = inp["evaluation_id"]
    if eid.endswith("-raise"):
        raise ApplicationError("evaluator crashed", non_retryable=True)
    if eid.endswith("-fail"):
        return {"evaluation_id": eid, "status": "failed", "error": "bad column"}
    if eid.endswith("-flaky") and activity.info().attempt == 1:
        raise ApplicationError("transient")
    return {"evaluation_id": eid, "status": "completed"}


_EV1 = ("tfc.temporal.evaluations.workflows", "RunEvaluationWorkflow")
_EVB = ("tfc.temporal.evaluations.workflows", "RunEvaluationBatchWorkflow")

# =============================================================================
# ground_truth
# =============================================================================


@activity.defn(name="generate_ground_truth_embeddings_activity")
async def gt_embed(inp: dict) -> dict:
    gid = inp["ground_truth_id"]
    if gid.endswith("-fail"):
        return {
            "ground_truth_id": gid,
            "rows_embedded": 0,
            "status": "failed",
            "error": "no rows",
        }
    if gid.endswith("-flaky") and activity.info().attempt == 1:
        raise ApplicationError("embedding provider 429")
    if gid.endswith("-sparse"):
        return {}
    return {"ground_truth_id": gid, "rows_embedded": 12, "status": "completed"}


async def _gt_drive(handle, env):
    """The workflow schedules its activity on the ``tasks_xl`` queue: serve it with a second worker."""
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    async with Worker(
        env.client,
        task_queue="tasks_xl",
        activities=[gt_embed],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        try:
            await handle.result()
        except Exception:
            pass


_GT = ("tfc.temporal.ground_truth.workflows", "GenerateGroundTruthEmbeddingsWorkflow")

# =============================================================================
# imagine
# =============================================================================


@activity.defn(name="fetch_trace_data")
async def im_fetch(inp: dict) -> str:
    return f"trace {inp['trace_id']}: 3 spans"


@activity.defn(name="run_llm_analysis")
async def im_llm(inp: dict) -> str:
    if inp["prompt"] == "fail":
        raise ApplicationError("provider rejected", non_retryable=True)
    if inp["prompt"] == "flaky" and activity.info().attempt < 3:
        raise ApplicationError("rate limited")
    return "## Analysis\nlooks fine"


@activity.defn(name="save_analysis_result")
async def im_save(inp: dict) -> None:
    return None


_IM = ("tfc.temporal.imagine.workflows", "ImagineAnalysisWorkflow")


def _im(case_id, prompt):
    return ImagineAnalysisInput(
        analysis_id=f"an-{case_id}",
        trace_id="tr-1",
        org_id="org-synthetic",
        prompt=prompt,
        project_id="pj-1",
    )


# =============================================================================
# insights
# =============================================================================


@activity.defn(name="insight_prepare")
async def in_prepare(inp: dict) -> list:
    if inp["run_id"].endswith("-prep-denied"):
        raise ApplicationError(
            "not allowed on this plan",
            "CAP-1",
            type="CapabilityDenied",
            non_retryable=True,
        )
    if inp["run_id"].endswith("-prep-other"):
        raise ApplicationError("kaboom", type="RuntimeError", non_retryable=True)
    n = 55 if "-big" in inp["run_id"] else 5
    return list(range(1, n + 1))


@activity.defn(name="insight_extract")
async def in_extract(inp: dict) -> None:
    if inp["run_id"].endswith("-model-error") and inp["unit_pks"][0] == 1:
        raise ApplicationError(
            "model overloaded", "MODEL-1", type="InsightModelError", non_retryable=True
        )
    return None


@activity.defn(name="insight_retry_failed")
async def in_retry(inp: dict) -> list:
    return [2, 3] if "-big" in inp["run_id"] else []


@activity.defn(name="insight_organise")
async def in_organise(inp: dict) -> None:
    return None


@activity.defn(name="insight_finish")
async def in_finish(inp: dict) -> dict:
    return {"run_id": inp["run_id"], "status": "done"}


@activity.defn(name="insight_fail")
async def in_fail(inp: dict) -> None:
    return None


_IN_ACTS = [in_prepare, in_extract, in_retry, in_organise, in_finish, in_fail]
_IN = ("tfc.temporal.insights.workflows", "InsightReportWorkflow")

# =============================================================================
# marketplace: GCPMarketplaceConsumerWorkflow
# =============================================================================

_DRAINS = {"n": 0}


@activity.defn(name="drain_gcp_marketplace_events_activity")
async def mp_drain() -> dict:
    # Events on the first two drains, idle afterwards; deterministic by activity id.
    seq = int(activity.info().activity_id)
    if seq <= 2:
        return {"events_processed": 3, "had_events": True}
    return {"events_processed": 0, "had_events": False}


_MP = ("tfc.temporal.marketplace.workflows", "GCPMarketplaceConsumerWorkflow")


async def _mp_stop(handle, env):
    await env.sleep(120)  # time skipping: several drain/wait iterations
    status = await handle.query("get_status")
    assert status["iteration"] >= 3, status
    await handle.signal("stop")


async def _mp_terminate(handle, env):
    await env.sleep(100)


CASES = [
    # ---- agent playground graph execution
    _pg("agentpg-graph-chain", "v-chain"),
    _pg("agentpg-graph-diamond-sinks", "v-diamond", **_SINKS),
    _pg("agentpg-graph-diamond-serial", "v-diamond", max_concurrent_nodes=1),
    _pg("agentpg-graph-module", "v-module", **_SINKS),
    _pg("agentpg-graph-module-badchild", "v-module-badchild"),
    _pg("agentpg-graph-module-setupfail", "v-module-setupfail"),
    _pg("agentpg-graph-node-failed-skips", "v-fail"),
    _pg("agentpg-graph-node-raises", "v-raise"),
    _pg("agentpg-graph-node-retry", "v-retry"),
    _pg("agentpg-graph-deadlock", "v-deadlock"),
    _pg("agentpg-graph-analyze-failed", "v-bad-analyze"),
    _pg("agentpg-graph-inject-failed", "v-bad-inject"),
    _pg(
        "agentpg-graph-native",
        "v-chain",
        native_context={"engine": "native", "nodes": 2},
    ),
    # ---- agent prompt optimiser
    Case(
        "apo-run-ok",
        _APO,
        args=[RunAgentPromptOptimiserWorkflowInput(run_id="run-apo-1")],
        activities=[apo_setup, apo_run, apo_finalize],
    ),
    Case(
        "apo-run-setup-retry",
        _APO,
        args=[RunAgentPromptOptimiserWorkflowInput(run_id="run-apo-2")],
        activities=[apo_setup_flaky, apo_run, apo_finalize],
    ),
    Case(
        "apo-run-failed",
        _APO,
        args=[RunAgentPromptOptimiserWorkflowInput(run_id="run-apo-3-boom")],
        activities=[apo_setup, apo_run, apo_finalize],
    ),
    Case(
        "apo-run-failed-finalize-failed",
        _APO,
        args=[
            RunAgentPromptOptimiserWorkflowInput(run_id="run-apo-4-boom-finalize-boom")
        ],
        activities=[apo_setup, apo_run, apo_finalize],
    ),
    Case(
        "apo-trial-no-scenarios",
        _ET,
        args=[
            EvaluateTrialWorkflowInput(
                run_id="run-apo-5", trial_number=1, agent_prompt="p"
            )
        ],
        activities=[apo_eval_scenario],
    ),
    Case(
        "apo-trial-scenarios",
        _ET,
        args=[
            EvaluateTrialWorkflowInput(
                run_id="run-apo-6",
                trial_number=2,
                agent_prompt="p",
                scenarios=_scenarios("ce-0", "ce-1", "ce-2"),
                evaluator_config=_EVAL_CFG,
            )
        ],
        activities=[apo_eval_scenario],
    ),
    Case(
        "apo-trial-scenario-failed",
        _ET,
        args=[
            EvaluateTrialWorkflowInput(
                run_id="run-apo-7",
                trial_number=3,
                agent_prompt="p",
                scenarios=_scenarios("ce-0", "ce-bad"),
            )
        ],
        activities=[apo_eval_scenario],
    ),
    # ---- monthly close (schedule-started, no input)
    Case(
        "monthly-close",
        ("tfc.temporal.billing.workflows", "MonthlyClosingWorkflow"),
        activities=[close_ok],
    ),
    Case(
        "monthly-close-retry",
        ("tfc.temporal.billing.workflows", "MonthlyClosingWorkflow"),
        activities=[close_flaky],
    ),
    # ---- dataset optimisation
    Case(
        "dsopt-run-ok",
        _DS,
        args=[DatasetOptimizationWorkflowInput(run_id="run-ds-1")],
        activities=[ds_setup, ds_run, ds_finalize],
    ),
    Case(
        "dsopt-run-failed",
        _DS,
        args=[DatasetOptimizationWorkflowInput(run_id="run-ds-2-boom")],
        activities=[ds_setup, ds_run, ds_finalize],
    ),
    Case(
        "dsopt-run-failed-finalize-failed",
        _DS,
        args=[DatasetOptimizationWorkflowInput(run_id="run-ds-3-boom2")],
        activities=[ds_setup, ds_run_boom2, ds_finalize],
    ),
    # ---- evaluations
    Case(
        "evals-single-ok",
        _EV1,
        args=[RunEvaluationWorkflowInput(evaluation_id="ev-1")],
        activities=[ev_single],
    ),
    Case(
        "evals-single-failed-status",
        _EV1,
        args=[RunEvaluationWorkflowInput(evaluation_id="ev-2-fail")],
        activities=[ev_single],
    ),
    Case(
        "evals-single-retry",
        _EV1,
        args=[RunEvaluationWorkflowInput(evaluation_id="ev-3-flaky")],
        activities=[ev_single],
    ),
    Case(
        "evals-batch-completed",
        _EVB,
        args=[
            RunEvaluationBatchWorkflowInput(
                evaluation_ids=["b1", "b2", "b3"], max_concurrent=2
            )
        ],
        activities=[ev_single],
    ),
    Case(
        "evals-batch-partial",
        _EVB,
        args=[
            RunEvaluationBatchWorkflowInput(
                evaluation_ids=["b1", "b2-fail", "b3-raise", "b4-flaky"],
                max_concurrent=2,
            )
        ],
        activities=[ev_single],
    ),
    Case(
        "evals-batch-all-failed",
        _EVB,
        args=[
            RunEvaluationBatchWorkflowInput(
                evaluation_ids=["b1-fail", "b2-raise"], max_concurrent=1
            )
        ],
        activities=[ev_single],
    ),
    Case(
        "evals-batch-empty",
        _EVB,
        args=[RunEvaluationBatchWorkflowInput(evaluation_ids=[])],
        activities=[ev_single],
    ),
    # ---- ground truth
    Case(
        "gt-embed-ok",
        _GT,
        args=[GenerateEmbeddingsWorkflowInput(ground_truth_id="gt-1")],
        activities=[gt_embed],
        drive=_gt_drive,
    ),
    Case(
        "gt-embed-failed-status",
        _GT,
        args=[GenerateEmbeddingsWorkflowInput(ground_truth_id="gt-2-fail")],
        activities=[gt_embed],
        drive=_gt_drive,
    ),
    Case(
        "gt-embed-retry",
        _GT,
        args=[GenerateEmbeddingsWorkflowInput(ground_truth_id="gt-3-flaky")],
        activities=[gt_embed],
        drive=_gt_drive,
    ),
    Case(
        "gt-embed-sparse-result",
        _GT,
        args=[GenerateEmbeddingsWorkflowInput(ground_truth_id="gt-4-sparse")],
        activities=[gt_embed],
        drive=_gt_drive,
    ),
    # ---- imagine
    Case(
        "imagine-analysis-ok",
        _IM,
        args=[_im("ok", "summarise")],
        activities=[im_fetch, im_llm, im_save],
    ),
    Case(
        "imagine-analysis-llm-retry",
        _IM,
        args=[_im("retry", "flaky")],
        activities=[im_fetch, im_llm, im_save],
    ),
    Case(
        "imagine-analysis-llm-failed",
        _IM,
        args=[_im("failed", "fail")],
        activities=[im_fetch, im_llm, im_save],
        drive=_expect_failure,
    ),
    # ---- insights
    Case(
        "insights-report-ok",
        _IN,
        args=[InsightRunInput(run_id="run-in-1")],
        activities=_IN_ACTS,
    ),
    Case(
        "insights-report-big-retry-pass",
        _IN,
        args=[InsightRunInput(run_id="run-in-2-big")],
        activities=_IN_ACTS,
    ),
    Case(
        "insights-report-denied",
        _IN,
        args=[InsightRunInput(run_id="run-in-3-prep-denied")],
        activities=_IN_ACTS,
        drive=_expect_failure,
    ),
    Case(
        "insights-report-model-error",
        _IN,
        args=[InsightRunInput(run_id="run-in-4-model-error")],
        activities=_IN_ACTS,
        drive=_expect_failure,
    ),
    Case(
        "insights-report-other-error",
        _IN,
        args=[InsightRunInput(run_id="run-in-5-prep-other")],
        activities=_IN_ACTS,
        drive=_expect_failure,
    ),
    # ---- marketplace consumer (long running)
    Case("marketplace-consumer-stop", _MP, activities=[mp_drain], drive=_mp_stop),
    Case(
        "marketplace-consumer-state-running",
        _MP,
        args=[ConsumerState(total_events_processed=7)],
        activities=[mp_drain],
        drive=_mp_terminate,
        terminate=True,
    ),
]
