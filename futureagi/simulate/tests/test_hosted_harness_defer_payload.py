"""Unit tests verifying hot HostedHarnessJob paths defer payload and preserve manifest fallbacks."""

from __future__ import annotations

import ast
from pathlib import Path

_SERVICES_DIR = Path(__file__).resolve().parents[1] / "services"


def _function_node(filename: str, func_name: str) -> ast.FunctionDef:
    tree = ast.parse((_SERVICES_DIR / filename).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            return node
    raise AssertionError(f"{func_name} not found in {filename}")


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
