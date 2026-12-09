"""Replay cases: simulate scenario workflows, SQL workbench workflows, TaskRunnerWorkflow.

All activities are deterministic stubs registered by the exact name the workflows use; ids are synthetic.
Stub behaviour is switched by flags carried in the (synthetic) inputs.

Harness workarounds used here (the harness itself is untouched):

* ``v2-multi-activity-graph-scenario`` cannot be reached by the harness ``legacy`` variant (it forces every
  patch id to False, i.e. the v1 path). A tiny module ``tfc_a_graph_v2`` is built at import time from the real
  workflows.py source with ``workflow.patched`` answering True only for the v2 id, so the v2 command sequence is
  recorded from the real workflow code. It is registered in ``sys.modules`` so replay can import it.
* SQL workflows run activities on the ``sql_workbench`` and ``tasks_s`` task queues, while the harness worker only
  polls the case queue; ``drive`` starts a second worker for those queues.
* Cases whose workflow ends in failure replace ``handle.result`` with a variant that swallows the failure so the
  harness can still fetch the (failed) history.
"""

from __future__ import annotations

import pathlib
import re
import sys
import types

from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from tfc.temporal.tests.replay.other.harness import Case

SIM = "tfc.temporal.simulate.workflows"


def _flag(inp, key, default=None):
    if isinstance(inp, dict):
        return inp.get(key, default)
    return default


def _fatal(msg: str):
    return ApplicationError(msg, non_retryable=True)


# ---------------------------------------------------------------------------------------------------------------
# v2 variant module (real source, patched() True only for the v2 id)
# ---------------------------------------------------------------------------------------------------------------


def _build_v2_module():
    real = __import__(SIM, fromlist=["x"])
    src = pathlib.Path(real.__file__).read_text()
    src = re.sub(r"\bworkflow\.patched\(", "_v2_only_patched(", src)
    mod = types.ModuleType("tfc_a_graph_v2")
    mod.__file__ = real.__file__
    mod.__package__ = real.__package__
    # While recording only the v2 id is taken; while replaying behave exactly like workflow.patched, because the
    # Replayer registers one class per workflow name (this variant shadows the real class for every graph history).
    mod.__dict__["_v2_only_patched"] = lambda pid: (
        mod.workflow.patched(pid)
        if (
            mod.workflow.unsafe.is_replaying()
            or pid == "v2-multi-activity-graph-scenario"
        )
        else False
    )
    sys.modules[mod.__name__] = mod
    exec(compile(src, real.__file__, "exec"), mod.__dict__)


_build_v2_module()
V2 = "tfc_a_graph_v2"


async def _swallow_failure(handle, env=None):
    """Make handle.result() return None even if the workflow failed."""
    orig = handle.result

    async def result(*a, **k):
        try:
            return await orig(*a, **k)
        except Exception:
            return None

    handle.result = result


# ---------------------------------------------------------------------------------------------------------------
# ScenarioGenerationWorkflow
# ---------------------------------------------------------------------------------------------------------------


@activity.defn(name="setup_generation_activity")
async def setup_generation(inp) -> dict:
    ds = _flag(inp, "dataset_id", "")
    if ds.endswith("setup-fail"):
        return {"status": "FAILED", "error": "setup stub failure"}
    return {
        "status": "READY",
        "generation_payload": {
            "flaky": ds.endswith("flaky"),
            "gen_fail": ds.endswith("gen-fail"),
        },
        "branch_metadata": [{"branch": "b1"}],
        "column_names": ["persona", "situation", "outcome"],
    }


@activity.defn(name="generate_synthetic_data_activity")
async def generate_synthetic(inp) -> dict:
    payload = _flag(inp, "generation_payload", {})
    if payload.get("gen_fail"):
        return {"status": "FAILED", "error": "generation stub failure"}
    flaky = payload.get("flaky", False)
    return {
        "status": "COMPLETED",
        "data": [
            {
                "persona": {"name": "p1", "flaky": flaky},
                "situation": "s1",
                "outcome": "o1",
            },
            {
                "persona": {"name": "p2", "flaky": flaky},
                "situation": "s2",
                "outcome": "o2",
            },
        ],
    }


@activity.defn(name="validate_personas_activity")
async def validate_personas(inp) -> dict:
    personas = _flag(inp, "personas", [])
    if any(p.get("flaky") for p in personas) and activity.info().attempt < 2:
        raise ApplicationError("transient validation stub failure")
    return {"validated_personas": [{**p, "validated": True} for p in personas]}


@activity.defn(name="persist_cells_activity")
async def persist_cells(inp) -> dict:
    if _flag(inp, "dataset_id", "").endswith("persist-fail"):
        return {"status": "FAILED", "error": "persist stub failure"}
    return {"status": "COMPLETED", "cells_created": 6}


def _sg_input(suffix: str) -> list:
    return [
        {
            "dataset_id": f"ds-{suffix}",
            "scenario_id": "scn-0001",
            "num_rows": 2,
            "description": "synthetic",
            "row_ids": ["r1", "r2"],
            "organization_id": "org-synthetic",
        }
    ]


_SG_ACTS = [setup_generation, generate_synthetic, validate_personas, persist_cells]
_SG = (SIM, "ScenarioGenerationWorkflow")

# ---------------------------------------------------------------------------------------------------------------
# AddScenarioRows / AddScenarioColumns / Create dataset / script
# ---------------------------------------------------------------------------------------------------------------


@activity.defn(name="generate_scenario_rows_activity")
async def generate_scenario_rows(inp) -> dict:
    if _flag(inp, "description") == "flaky" and activity.info().attempt < 2:
        raise ApplicationError("transient rows stub failure")
    if _flag(inp, "description") == "fatal":
        raise _fatal("rows stub fatal failure")
    return {"status": "COMPLETED", "rows_generated": _flag(inp, "num_rows", 0)}


@activity.defn(name="add_scenario_columns_activity")
async def add_scenario_columns(inp) -> dict:
    if len(_flag(inp, "columns_info", [])) > 1 and activity.info().attempt < 2:
        raise ApplicationError("transient columns stub failure")
    return {"status": "COMPLETED", "columns_added": len(_flag(inp, "columns_info", []))}


@activity.defn(name="create_dataset_scenario_activity")
async def create_dataset_scenario(inp) -> dict:
    if _flag(inp, "validated_data", {}).get("fail"):
        return {
            "scenario_id": inp["scenario_id"],
            "status": "FAILED",
            "error": "dataset stub failure",
        }
    return {
        "scenario_id": inp["scenario_id"],
        "dataset_id": "ds-created-01",
        "status": "COMPLETED",
    }


@activity.defn(name="create_script_scenario_activity")
async def create_script_scenario(inp) -> dict:
    if _flag(inp, "validated_data", {}).get("fatal"):
        raise _fatal("script stub fatal failure")
    return {
        "scenario_id": inp["scenario_id"],
        "dataset_id": "ds-script-01",
        "status": "COMPLETED",
    }


# ---------------------------------------------------------------------------------------------------------------
# CreateGraphScenarioWorkflow stubs (v1 / v2 / v3)
# ---------------------------------------------------------------------------------------------------------------


@activity.defn(name="create_graph_scenario_activity")
async def create_graph_v1(inp) -> dict:
    return {
        "scenario_id": inp["scenario_id"],
        "dataset_id": "ds-graph-v1",
        "status": "COMPLETED",
    }


def _scn(inp) -> str:
    return _flag(inp, "validated_data", {}).get("scn", "default")


@activity.defn(name="prepare_scenario_activity")
async def prepare_scenario(inp) -> dict:
    scn = _scn(inp)
    if scn == "prepare_fail":
        return {"status": "FAILED", "error": "prepare stub failure"}
    out = {
        "status": "COMPLETED",
        "graph_id": "graph-01",
        "agent_context": {"agent": "synthetic"},
        "agent_definition_data": {"name": "agent-x"},
        "configuration_snapshot": {"v": 1},
        "no_of_rows": 5,
        "custom_columns": [],
        "property_list": [],
        "custom_instruction": None,
        "mode": "voice",
        "intent_dict": {"i1": "intent one", "i2": "intent two"},
        "num_branches": 4,
        "selected_metadata_redis_key": "k:selected",
        "branch_metadata_lookup_redis_key": "k:lookup",
    }
    if scn == "no_intents":
        out["intent_dict"] = {}
    elif scn == "inline":
        out.update(
            selected_metadata_redis_key=None,
            branch_metadata_lookup_redis_key=None,
            selected_metadata=[{"b": 1}],
            branch_metadata_lookup={"b": {"x": 1}},
            num_branches=0,
            no_of_rows=4,
        )
    elif scn == "skip_batch":
        out.update(no_of_rows=1, num_branches=0)
    elif scn == "bad_intent":
        out["intent_dict"] = {"bad": "failing intent", "i2": "intent two"}
    elif scn == "all_bad":
        out["intent_dict"] = {"bad": "failing intent"}
    elif scn == "validate_fail":
        out["mode"] = "validate_fail"
    elif scn == "dataset_fail":
        out["mode"] = "dataset_fail"
    return out


@activity.defn(name="generate_cases_for_intent_activity")
async def generate_cases_for_intent(inp) -> dict:
    iid = _flag(inp, "intent_id")
    if iid == "bad":
        raise _fatal("intent stub fatal failure")
    cases = [
        {"intent": iid, "n": i} for i in range(min(_flag(inp, "batch_size", 1), 2))
    ]
    out = {"status": "COMPLETED", "categorized_branches": {f"{iid}-b": "cat"}}
    if _flag(inp, "selected_metadata_redis_key"):
        out["cases_redis_key"] = f"k:cases:{iid}"
    else:
        out["cases"] = cases
    return out


@activity.defn(name="validate_and_enrich_cases_activity")
async def validate_and_enrich(inp) -> dict:
    if _flag(inp, "mode") == "validate_fail":
        return {"status": "FAILED", "error": "validate stub failure"}
    if _flag(inp, "case_redis_keys"):
        return {"status": "COMPLETED", "validated_cases_redis_key": "k:validated"}
    return {"status": "COMPLETED", "validated_cases": [{"v": 1}]}


@activity.defn(name="create_scenario_dataset_activity")
async def create_scenario_dataset(inp) -> dict:
    if _flag(inp, "name") == "dataset_fail":
        return {"status": "FAILED", "error": "dataset stub failure"}
    return {"status": "COMPLETED", "dataset_id": "ds-graph-01"}


@activity.defn(name="finalize_graph_scenario_activity")
async def finalize_graph(inp) -> dict:
    failed = not _flag(inp, "dataset_id")
    return {
        "scenario_id": inp["scenario_id"],
        "dataset_id": None if failed else inp["dataset_id"],
        "status": "FAILED" if failed else "COMPLETED",
    }


# v2-only activities
@activity.defn(name="extract_intents_activity")
async def extract_intents(inp) -> dict:
    # scenario flag is not forwarded; derive it from no_of_rows (5 -> intents, 3 -> none)
    if _flag(inp, "no_of_rows") == 3:
        return {"status": "COMPLETED", "intent_dict": {}}
    return {"status": "COMPLETED", "intent_dict": {"i1": "one", "i2": "two"}}


@activity.defn(name="process_branches_activity")
async def process_branches(inp) -> dict:
    return {
        "status": "COMPLETED",
        "branches_metadata": [{"b": 1}, {"b": 2}, {"b": 3}, {"b": 4}],
        "branch_metadata_lookup": {"b": {"x": 1}},
    }


@activity.defn(name="categorize_and_validate_activity")
async def categorize_and_validate(inp) -> dict:
    return {"status": "COMPLETED", "validated_cases": _flag(inp, "cases", [])}


@activity.defn(name="setup_graph_scenario_activity")
async def setup_graph_v2_switch(inp) -> dict:
    scn = _scn(inp)
    if scn == "setup_fail":
        return {"status": "FAILED", "error": "setup stub failure"}
    return {
        "status": "COMPLETED",
        "graph_id": "graph-01",
        "agent_definition_data": {"name": "agent-x"},
        "no_of_rows": 3 if scn == "no_intents" else 5,
        "custom_columns": [],
        "property_list": [],
        "transcripts": {},
        "custom_instruction": None,
        "mode": "voice",
    }


_V3_ACTS = [
    prepare_scenario,
    generate_cases_for_intent,
    validate_and_enrich,
    create_scenario_dataset,
    finalize_graph,
]
_V2_ACTS = [
    setup_graph_v2_switch,
    extract_intents,
    process_branches,
    generate_cases_for_intent,
    categorize_and_validate,
    create_scenario_dataset,
    finalize_graph,
]


def _graph_input(scn: str, name: str = "Synthetic Graph") -> list:
    return [
        {
            "scenario_id": "scn-graph-01",
            "validated_data": {
                "scn": scn,
                "name": name,
                "description": "d",
                "personas": ["p-1"],
            },
        }
    ]


def _graph_case(cid, scn, *, legacy=False, name="Synthetic Graph", swallow=False):
    return Case(
        cid,
        (SIM, "CreateGraphScenarioWorkflow"),
        args=_graph_input(scn, name),
        activities=[*_V3_ACTS, create_graph_v1],
        legacy=legacy,
        drive=_swallow_failure if swallow else None,
    )


def _graph_v2_case(cid, scn):
    return Case(
        cid,
        (V2, "CreateGraphScenarioWorkflow"),
        args=_graph_input(scn),
        activities=[*_V2_ACTS],
    )


# ---------------------------------------------------------------------------------------------------------------
# SQL workbench + TaskRunner
# ---------------------------------------------------------------------------------------------------------------


@activity.defn(name="sql.stub.run")
async def sql_run(inp) -> dict:
    return {"rows": 3, "args": inp["args"]}


@activity.defn(name="sql.stub.explode")
async def sql_explode(inp) -> dict:
    raise _fatal("sql stub driver failure")


@activity.defn(name="tracer.sql_workbench.fail_execution")
async def sql_fail_execution(inp) -> dict:
    return {"marked": True}


@activity.defn(name="tracer.sql_workbench.purge_expired_results")
async def sql_purge(inp) -> dict:
    return {"purged": 0}


async def _sql_drive(handle, env):
    """Run the SQL queues' worker for the duration of the workflow (and tolerate a failed result)."""
    async with (
        Worker(
            env.client,
            task_queue="sql_workbench",
            activities=[sql_run, sql_explode],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
        Worker(
            env.client,
            task_queue="tasks_s",
            activities=[sql_fail_execution, sql_purge],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        try:
            await handle.result()
        except Exception:
            pass
    await _swallow_failure(handle)


SQLX = "tfc.temporal.sql_workbench"
TR = "tfc.temporal.drop_in.workflow"


@activity.defn(name="task.stub.ok")
async def task_ok(inp) -> dict:
    return {"echo": inp["args"], "kw": inp["kwargs"]}


@activity.defn(name="task.stub.flaky")
async def task_flaky(inp) -> dict:
    if activity.info().attempt < 2:
        raise ApplicationError("transient task stub failure")
    return {"attempt": activity.info().attempt}


@activity.defn(name="task.stub.fatal")
async def task_fatal(inp) -> dict:
    raise _fatal("task stub fatal failure")


_TASK_ACTS = [task_ok, task_flaky, task_fatal]


def _task(name, **kw) -> list:
    return [{"activity_name": name, "args": [1, "two"], "kwargs": {"k": "v"}, **kw}]


CASES = [
    Case("simgen-happy", _SG, args=_sg_input("ok"), activities=_SG_ACTS),
    Case("simgen-flaky-validate", _SG, args=_sg_input("flaky"), activities=_SG_ACTS),
    Case("simgen-setup-failed", _SG, args=_sg_input("setup-fail"), activities=_SG_ACTS),
    Case(
        "simgen-generate-failed", _SG, args=_sg_input("gen-fail"), activities=_SG_ACTS
    ),
    Case(
        "simgen-persist-failed",
        _SG,
        args=_sg_input("persist-fail"),
        activities=_SG_ACTS,
    ),
    Case(
        "simrows-happy",
        (SIM, "AddScenarioRowsWorkflow"),
        args=[
            {
                "dataset_id": "ds-1",
                "scenario_id": "scn-1",
                "num_rows": 3,
                "description": "synthetic",
                "row_ids": ["r1"],
            }
        ],
        activities=[generate_scenario_rows],
    ),
    Case(
        "simrows-flaky",
        (SIM, "AddScenarioRowsWorkflow"),
        args=[
            {
                "dataset_id": "ds-1",
                "scenario_id": "scn-1",
                "num_rows": 2,
                "description": "flaky",
                "row_ids": [],
            }
        ],
        activities=[generate_scenario_rows],
    ),
    Case(
        "simrows-fatal",
        (SIM, "AddScenarioRowsWorkflow"),
        args=[
            {
                "dataset_id": "ds-1",
                "scenario_id": "scn-1",
                "num_rows": 2,
                "description": "fatal",
                "row_ids": [],
            }
        ],
        activities=[generate_scenario_rows],
        drive=_swallow_failure,
    ),
    Case(
        "simcols-happy",
        (SIM, "AddScenarioColumnsWorkflow"),
        args=[
            {
                "dataset_id": "ds-1",
                "scenario_id": "scn-1",
                "columns_info": [{"name": "c1"}],
                "column_ids": ["x1"],
            }
        ],
        activities=[add_scenario_columns],
    ),
    Case(
        "simcols-flaky",
        (SIM, "AddScenarioColumnsWorkflow"),
        args=[
            {
                "dataset_id": "ds-1",
                "scenario_id": "scn-1",
                "columns_info": [{"name": "c1"}, {"name": "c2"}],
                "column_ids": ["x1", "x2"],
            }
        ],
        activities=[add_scenario_columns],
    ),
    Case(
        "simdataset-happy",
        (SIM, "CreateDatasetScenarioWorkflow"),
        args=[
            {"user_id": "u-1", "validated_data": {"name": "n"}, "scenario_id": "scn-1"}
        ],
        activities=[create_dataset_scenario],
    ),
    Case(
        "simdataset-failed-status",
        (SIM, "CreateDatasetScenarioWorkflow"),
        args=[
            {"user_id": "u-1", "validated_data": {"fail": True}, "scenario_id": "scn-1"}
        ],
        activities=[create_dataset_scenario],
    ),
    Case(
        "simscript-happy",
        (SIM, "CreateScriptScenarioWorkflow"),
        args=[{"validated_data": {"name": "n"}, "scenario_id": "scn-1"}],
        activities=[create_script_scenario],
    ),
    Case(
        "simscript-fatal",
        (SIM, "CreateScriptScenarioWorkflow"),
        args=[{"validated_data": {"fatal": True}, "scenario_id": "scn-1"}],
        activities=[create_script_scenario],
        drive=_swallow_failure,
    ),
    # graph: v3 (current) + v1 (legacy variant, no marker)
    _graph_case("simgraph-v3-intents", "default", legacy=True),
    _graph_case("simgraph-v3-no-intents", "no_intents", legacy=True),
    _graph_case("simgraph-v3-inline-compat", "inline", legacy=True),
    _graph_case("simgraph-v3-skip-batch", "skip_batch", legacy=True),
    _graph_case("simgraph-v3-intent-failed", "bad_intent", legacy=True),
    _graph_case("simgraph-v3-all-intents-failed", "all_bad", legacy=True),
    _graph_case("simgraph-v3-prepare-failed", "prepare_fail", legacy=True),
    _graph_case("simgraph-v3-validate-failed", "validate_fail", legacy=True),
    _graph_case(
        "simgraph-v3-dataset-failed", "dataset_fail", legacy=True, name="dataset_fail"
    ),
    # graph: v2 branch (module built from real source, only v2 patch id True)
    _graph_v2_case("simgraph-v2-intents", "default"),
    _graph_v2_case("simgraph-v2-no-intents", "no_intents"),
    _graph_v2_case("simgraph-v2-setup-failed", "setup_fail"),
    # SQL workbench
    Case(
        "sqlexec-happy",
        (SQLX, "SQLExecutionWorkflow"),
        args=[{"activity_name": "sql.stub.run", "args": ["select 1"], "kwargs": {}}],
        activities=[],
        drive=_sql_drive,
    ),
    Case(
        "sqlexec-failed",
        (SQLX, "SQLExecutionWorkflow"),
        args=[
            {"activity_name": "sql.stub.explode", "args": ["select 2"], "kwargs": {}}
        ],
        activities=[],
        drive=_sql_drive,
    ),
    Case(
        "sqlretention-happy",
        (SQLX, "SQLRetentionWorkflow"),
        activities=[],
        drive=_sql_drive,
    ),
    # TaskRunner
    Case(
        "taskrunner-happy",
        (TR, "TaskRunnerWorkflow"),
        args=_task("task.stub.ok"),
        activities=_TASK_ACTS,
    ),
    Case(
        "taskrunner-custom-limits",
        (TR, "TaskRunnerWorkflow"),
        args=_task(
            "task.stub.ok", time_limit=600, schedule_to_start_timeout=120, max_retries=0
        ),
        activities=_TASK_ACTS,
    ),
    Case(
        "taskrunner-flaky-default-retry",
        (TR, "TaskRunnerWorkflow"),
        args=_task("task.stub.flaky"),
        activities=_TASK_ACTS,
    ),
    Case(
        "taskrunner-flaky-custom-retry",
        (TR, "TaskRunnerWorkflow"),
        args=_task("task.stub.flaky", max_retries=2, retry_delay=2),
        activities=_TASK_ACTS,
    ),
    Case(
        "taskrunner-fatal",
        (TR, "TaskRunnerWorkflow"),
        args=_task("task.stub.fatal", max_retries=0),
        activities=_TASK_ACTS,
        drive=_swallow_failure,
    ),
]
