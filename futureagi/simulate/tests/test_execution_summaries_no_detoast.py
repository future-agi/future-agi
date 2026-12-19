"""Regression tests proving summary polling avoids detoasting execution_metadata."""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock, patch

from simulate.constants.run_unfinished import UnfinishedReason
from simulate.selectors import run_resume
from simulate.services.harness_usage import NATIVE_RUN_BUDGET_KEY


class _DeferredExecution:
    """Mimics a TestExecution loaded with .only() excluding execution_metadata."""

    def __init__(
        self, exec_id: str, status: str, *, deferred: bool = True, metadata=None
    ):
        self.id = exec_id
        self.status = status
        self._deferred = deferred
        self._metadata = metadata

    def get_deferred_fields(self) -> set[str]:
        return {"execution_metadata"} if self._deferred else set()

    @property
    def execution_metadata(self):
        if self._deferred:
            raise AssertionError(
                "execution_metadata must not be detoasted via deferred load"
            )
        return self._metadata


def test_execution_summaries_query_excludes_execution_metadata():
    """_execution_summaries must not select execution_metadata in .only(...)."""
    views_path = Path(__file__).resolve().parents[1] / "views" / "run_test.py"
    tree = ast.parse(views_path.read_text(encoding="utf-8"))
    func = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_execution_summaries"
    )
    only_calls = [
        node
        for node in ast.walk(func)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "only"
    ]
    assert len(only_calls) == 1
    selected_fields = [
        arg.value
        for arg in only_calls[0].args
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
    ]
    assert "execution_metadata" not in selected_fields
    assert {"id", "status", "created_at", "agent_version__version_name"}.issubset(
        set(selected_fields)
    )


def test_status_reasons_skips_metadata_query_when_completed_or_hosted():
    """Completed runs and hosted runs with a job row never query execution_metadata."""
    completed = _DeferredExecution(
        "exec-1", run_resume.TestExecution.ExecutionStatus.COMPLETED
    )
    hosted_failed = _DeferredExecution(
        "exec-2", run_resume.TestExecution.ExecutionStatus.FAILED
    )

    job_rows = [
        {
            "test_execution_id": "exec-2",
            "id": "job-2",
            "state": run_resume.HostedHarnessJob.State.FAILED,
            "cancel_reason": None,
            "limit_reached_at": None,
            "attempt_reason": "ttl_exceeded",
            "attempt_failure_domain": None,
            "attempt_failure_code": None,
            "usage_limit": None,
        }
    ]
    with (
        patch.object(run_resume, "_settled_job_rows", return_value=job_rows),
        patch.object(run_resume.TestExecution, "no_workspace_objects") as mock_mgr,
    ):
        reasons = run_resume.status_reasons([completed, hosted_failed])

    assert reasons == {
        "exec-1": None,
        "exec-2": UnfinishedReason.TIMED_OUT,
    }
    mock_mgr.filter.assert_not_called()


def test_status_reasons_batches_deferred_fallback_json_keys_without_detoast():
    """Non-hosted failed/cancelled runs with deferred execution_metadata use one narrow JSON-key query."""
    timed_out = _DeferredExecution(
        "exec-to", run_resume.TestExecution.ExecutionStatus.FAILED
    )
    usage_limit = _DeferredExecution(
        "exec-ul", run_resume.TestExecution.ExecutionStatus.FAILED
    )
    check_err = _DeferredExecution(
        "exec-pe", run_resume.TestExecution.ExecutionStatus.CANCELLED
    )
    no_reason = _DeferredExecution(
        "exec-none", run_resume.TestExecution.ExecutionStatus.FAILED
    )

    fake_values = [
        {
            "id": "exec-to",
            "_meta_status_reason": "timed_out",
            "_meta_native_budget": None,
        },
        {
            "id": "exec-ul",
            "_meta_status_reason": None,
            "_meta_native_budget": {"limit_reached_at": "2026-12-19T00:00:00Z"},
        },
        {
            "id": "exec-pe",
            "_meta_status_reason": None,
            "_meta_native_budget": {
                "usage_limit": {"allowed": False, "error_code": "usage_check_failed"}
            },
        },
        {"id": "exec-none", "_meta_status_reason": None, "_meta_native_budget": None},
    ]
    fake_qs = MagicMock()
    fake_qs.annotate.return_value = fake_qs
    fake_qs.values.return_value = fake_values

    with (
        patch.object(run_resume, "_settled_job_rows", return_value=[]),
        patch.object(run_resume.TestExecution, "no_workspace_objects") as mock_mgr,
    ):
        mock_mgr.filter.return_value = fake_qs
        reasons = run_resume.status_reasons(
            [timed_out, usage_limit, check_err, no_reason]
        )

    assert reasons == {
        "exec-to": UnfinishedReason.TIMED_OUT,
        "exec-ul": UnfinishedReason.USAGE_LIMIT,
        "exec-pe": UnfinishedReason.PLATFORM_ERROR,
        "exec-none": None,
    }
    mock_mgr.filter.assert_called_once_with(
        id__in=["exec-to", "exec-ul", "exec-pe", "exec-none"]
    )
    fake_qs.values.assert_called_once_with(
        "id", "_meta_status_reason", "_meta_native_budget"
    )


def test_status_reasons_still_reads_loaded_execution_metadata_in_memory():
    """Non-deferred executions keep reading execution_metadata directly without extra DB queries."""
    loaded = _DeferredExecution(
        "exec-loaded",
        run_resume.TestExecution.ExecutionStatus.FAILED,
        deferred=False,
        metadata={NATIVE_RUN_BUDGET_KEY: {"limit_reached_at": "2026-12-19T00:00:00Z"}},
    )
    with (
        patch.object(run_resume, "_settled_job_rows", return_value=[]),
        patch.object(run_resume.TestExecution, "no_workspace_objects") as mock_mgr,
    ):
        reasons = run_resume.status_reasons([loaded])

    assert reasons == {"exec-loaded": UnfinishedReason.USAGE_LIMIT}
    mock_mgr.filter.assert_not_called()
