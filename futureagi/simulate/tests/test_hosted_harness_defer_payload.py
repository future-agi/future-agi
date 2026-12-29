"""Unit tests verifying hot HostedHarnessJob paths defer payload and preserve manifest fallbacks."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

_SERVICES_DIR = Path(__file__).resolve().parents[1] / "services"


def _function_node(filename: str, func_name: str) -> ast.FunctionDef:
    tree = ast.parse((_SERVICES_DIR / filename).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            return node
    raise AssertionError(f"{func_name} not found in {filename}")


def _exec_function(filename: str, func_name: str, extra_globals: dict[str, Any]) -> Any:
    """Compile and return a single function directly from its service source file."""
    node = _function_node(filename, func_name)
    future_import = ast.ImportFrom(
        module="__future__", names=[ast.alias(name="annotations")], level=0
    )
    module = ast.Module(body=[future_import, node], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace: dict[str, Any] = {"Any": Any, **extra_globals}
    exec(compile(module, str(_SERVICES_DIR / filename), "exec"), namespace)  # noqa: S102
    return namespace[func_name]


def _defer_args(node: ast.AST) -> list[str]:
    found: list[str] = []
    for child in ast.walk(node):
        if (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr == "defer"
        ):
            for arg in child.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    found.append(arg.value)
    return found


def test_hosted_harness_update_execution_counts_does_not_defer_payload() -> None:
    # update_execution_counts passes locked_job into current_run_receipts(), which
    # reads job.payload; deferring payload there would trigger a second SELECT under lock.
    update_fn = _function_node("hosted_harness.py", "update_execution_counts")
    assert "payload" not in _defer_args(update_fn)

    lock_fn = _function_node("hosted_harness.py", "_lock_job_and_current_attempt")
    kwonly = [arg.arg for arg in lock_fn.args.kwonlyargs]
    assert "defer_payload" not in kwonly


def test_hosted_harness_scenario_registration_locks_defer_payload() -> None:
    for fn_name in ("provision_job_scenarios", "begin_scenarios"):
        fn = _function_node("hosted_harness.py", fn_name)
        assert "payload" in _defer_args(fn), f"{fn_name} should defer payload"


def test_hosted_harness_ingestion_hot_paths_defer_payload() -> None:
    events_fn = _function_node("hosted_harness_ingestion.py", "ingest_event_batch")
    assert _defer_args(events_fn) == ["job__payload"]

    artifact_fn = _function_node("hosted_harness_ingestion.py", "ingest_artifact")
    artifact_defers = _defer_args(artifact_fn)
    assert artifact_defers.count("payload") == 3
    assert artifact_defers.count("job__payload") == 2

    manifest_fn = _function_node("hosted_harness_ingestion.py", "ingest_manifest")
    manifest_defers = _defer_args(manifest_fn)
    assert "job__payload" in manifest_defers
    assert "payload" in manifest_defers

    # ingest_result_receipt reads job.payload; it must not defer payload.
    receipt_fn = _function_node("hosted_harness_ingestion.py", "ingest_result_receipt")
    assert _defer_args(receipt_fn) == []


def test_harness_usage_hot_paths_defer_payload() -> None:
    flush_fn = _function_node(
        "harness_usage.py", "flush_pending_sandbox_runtime_events"
    )
    assert _defer_args(flush_fn) == ["job__payload"]

    cancel_fn = _function_node(
        "harness_usage.py", "_cancel_sandbox_workflow_after_credit_cap"
    )
    assert _defer_args(cancel_fn) == ["payload"]


def test_rl_runs_episode_count_falls_back_to_scenario_count() -> None:
    for fn_name in ("run_view", "fail_fast_if_policy_not_routed"):
        fn = _function_node("rl_runs.py", fn_name)
        src = ast.unparse(fn)
        assert "execution_manifest" in src
        assert "scenario_count" in src


def test_execution_manifest_for_job_reads_rows_and_falls_back() -> None:
    row = SimpleNamespace(
        execution_key="sc-1__t1",
        trial_index=1,
        call_execution_id="call-1",
        source_scenario=SimpleNamespace(
            scenario_key="sc-1",
            scenario_id="scen-1",
            dataset_row_id="row-1",
        ),
    )

    def _make_manager(rows: list[Any]) -> MagicMock:
        qs = MagicMock()
        qs.select_related.return_value = qs
        qs.order_by.return_value = rows
        mgr = MagicMock()
        mgr.filter.return_value = qs
        return mgr

    fake_model = SimpleNamespace(no_workspace_objects=_make_manager([row]))
    fn = _exec_function(
        "hosted_harness.py",
        "execution_manifest_for_job",
        {"HostedHarnessJob": Any, "HostedHarnessExecution": fake_model},
    )

    job_without_payload_manifest = SimpleNamespace(id="job-1", payload={"metadata": {}})
    assert fn(job_without_payload_manifest) == [
        {
            "execution_key": "sc-1__t1",
            "scenario_key": "sc-1",
            "scenario_id": "scen-1",
            "dataset_row_id": "row-1",
            "trial_index": 1,
            "call_execution_id": "call-1",
        }
    ]
    fake_model.no_workspace_objects.filter.assert_called_once_with(job_id="job-1")

    legacy_manifest = [{"execution_key": "legacy-1", "scenario_key": "legacy"}]
    fake_model.no_workspace_objects = _make_manager([])
    legacy_job = SimpleNamespace(
        id="job-2", payload={"metadata": {"execution_manifest": legacy_manifest}}
    )
    assert fn(legacy_job) == legacy_manifest


def test_is_fast_simulation_poll_job_supports_execution_rows_without_payload_manifest() -> (
    None
):
    def _make_model(*, exists_value: bool) -> Any:
        qs = MagicMock()
        qs.exists.return_value = exists_value
        mgr = MagicMock()
        mgr.filter.return_value = qs
        return SimpleNamespace(no_workspace_objects=mgr)

    row_model = _make_model(exists_value=True)
    fn = _exec_function(
        "hosted_harness_gateway.py",
        "is_fast_simulation_poll_job",
        {"HostedHarnessJob": Any, "HostedHarnessExecution": row_model},
    )

    # Row-backed simulation_only job qualifies even when payload.metadata omits execution_manifest.
    row_backed_job = SimpleNamespace(
        id="job-rows", payload={"metadata": {"simulation_only": True}}
    )
    assert fn(row_backed_job) is True
    row_model.no_workspace_objects.filter.assert_called_once_with(job_id="job-rows")

    # Excluded authoring-freeze modes never hit the DB and return False.
    excluded_model = _make_model(exists_value=True)
    fn_excluded = _exec_function(
        "hosted_harness_gateway.py",
        "is_fast_simulation_poll_job",
        {"HostedHarnessJob": Any, "HostedHarnessExecution": excluded_model},
    )
    for key in ("provided_bundle", "scenario_extend"):
        excluded_job = SimpleNamespace(
            id="job-ex",
            payload={"metadata": {"simulation_only": True, key: True}},
        )
        assert fn_excluded(excluded_job) is False
    excluded_model.no_workspace_objects.filter.assert_not_called()

    # Simulation-only job with neither manifest nor rows returns False.
    empty_model = _make_model(exists_value=False)
    fn_empty = _exec_function(
        "hosted_harness_gateway.py",
        "is_fast_simulation_poll_job",
        {"HostedHarnessJob": Any, "HostedHarnessExecution": empty_model},
    )
    assert fn_empty(row_backed_job) is False


def test_prepare_dispatch_payload_hydrates_manifest_for_simulation_only_jobs() -> None:
    fn = _function_node("hosted_harness_gateway.py", "prepare_dispatch_payload")
    src = ast.unparse(fn)
    assert "execution_manifest_for_job" in src
    assert "simulation_only" in src


def test_run_creation_and_alk_call_detection_fallback_without_manifest() -> None:
    fn_is_alk = _exec_function(
        "alk_simulate_ingestion.py",
        "_is_alk_provisioned_call",
        {"CallExecution": Any, "GROUPED_SCENARIOS_ORIGIN": "grouped_scenarios"},
    )
    call_with_job_id = SimpleNamespace(
        test_execution=SimpleNamespace(execution_metadata={"harness_job_id": "job-1"}),
        scenario=None,
    )
    assert fn_is_alk(call_with_job_id) is True

    call_without_markers = SimpleNamespace(
        test_execution=SimpleNamespace(execution_metadata={}),
        scenario=SimpleNamespace(metadata={}),
    )
    assert fn_is_alk(call_without_markers) is False

    create_run_src = ast.unparse(
        _function_node("hosted_harness.py", "create_selected_harness_run")
    )
    assert "planned_calls=len(manifest)" in create_run_src

    provider_src = (_SERVICES_DIR / "harness_provider.py").read_text(encoding="utf-8")
    assert (
        '"total_calls": len(manifest) or int(child.scenario_count or 0)' in provider_src
    )


def test_create_selected_harness_run_omits_duplicated_manifest_json() -> None:
    create_run_src = ast.unparse(
        _function_node("hosted_harness.py", "create_selected_harness_run")
    )
    assert "'execution_manifest'" not in create_run_src
    assert "'harness_executions'" not in create_run_src
    assert "execution_manifest=manifest" in create_run_src


def test_build_expected_call_executions_accepts_explicit_manifest() -> None:
    captured: list[list[dict[str, Any]]] = []

    def _fake_build(test_execution: Any, manifest: list[dict[str, Any]]) -> list[Any]:
        captured.append(manifest)
        return ["built"]

    fn = _exec_function(
        "alk_simulate_ingestion.py",
        "_build_expected_call_executions",
        {
            "TestExecution": Any,
            "CallExecution": Any,
            "_build_manifest_call_executions": _fake_build,
        },
    )
    explicit = [{"execution_key": "k1", "scenario_id": "s1", "trial_index": 1}]
    exec_without_meta = SimpleNamespace(execution_metadata={})
    assert fn(exec_without_meta, execution_manifest=explicit) == ["built"]
    assert captured[-1] == explicit

    legacy = [{"execution_key": "k2", "scenario_id": "s2", "trial_index": 1}]
    exec_with_legacy = SimpleNamespace(
        execution_metadata={"harness_executions": legacy}
    )
    assert fn(exec_with_legacy) == ["built"]
    assert captured[-1] == legacy


def test_scope_dispatch_to_rerun_uses_chosen_count_without_payload_manifest() -> None:
    fn = _exec_function(
        "hosted_harness.py",
        "scope_dispatch_to_rerun",
        {"RERUN_EXECUTION_KEYS": "rerun_execution_keys"},
    )
    payload = {
        "scenario_count": 20,
        "runtime": {"parallelism": 4},
        "metadata": {
            "simulation_only": True,
            "rerun_execution_keys": ["e0", "e1", "e2", "e3"],
        },
    }
    scoped = fn(payload)
    assert scoped["scenario_count"] == 4
    assert "rerun_execution_keys" not in scoped["metadata"]
    assert "execution_manifest" not in scoped["metadata"]

    legacy_payload = {
        "scenario_count": 20,
        "metadata": {
            "execution_manifest": [{"execution_key": f"e{i}"} for i in range(20)],
            "rerun_execution_keys": ["e0", "e1", "e2", "e3"],
        },
    }
    legacy_scoped = fn(legacy_payload)
    assert legacy_scoped["scenario_count"] == 4
    assert len(legacy_scoped["metadata"]["execution_manifest"]) == 4
