"""Regression tests for summary polling of run executions.

Summary rows no longer load the whole execution_metadata column. Completed runs
and hosted runs with a job row never read it. Non-hosted failed or cancelled
runs read only the status_reason and run_budget keys in one batched query
(the database still reads the stored value to extract those keys).
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from simulate.constants.run_unfinished import UnfinishedReason
from simulate.models import AgentDefinition, AgentVersion, RunTest, TestExecution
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


def _status_reasons(
    executions: list[_DeferredExecution],
) -> dict[Any, UnfinishedReason | None]:
    """status_reasons over stand-ins for rows loaded with .only()."""
    return run_resume.status_reasons(cast("list[Any]", executions))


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
        reasons = _status_reasons([completed, hosted_failed])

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
        reasons = _status_reasons([timed_out, usage_limit, check_err, no_reason])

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
        reasons = _status_reasons([loaded])

    assert reasons == {"exec-loaded": UnfinishedReason.USAGE_LIMIT}
    mock_mgr.filter.assert_not_called()


# Keys the runs filter index reads from each summary row (executionToRun in
# frontend/src/api/simulate-environments/runs.js).
_SUMMARY_ROW_KEYS = {
    "id",
    "status",
    "agent_version",
    "stop",
    "status_reason",
    "environment_version",
    "suite_version",
    "pinned_agent_version",
    "agent_differs",
    "split",
    "locked_version",
}


@pytest.mark.django_db
def test_summary_endpoint_reads_reasons_from_json_keys(auth_client, user, workspace):
    """The summary endpoint derives every fallback reason from the narrow JSON-key query."""
    agent = AgentDefinition.objects.create(
        agent_name="Summary json keys agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=user.organization,
        workspace=workspace,
        languages=["en"],
    )
    agent_version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    run_test = RunTest.objects.create(
        name="Summary json keys run test",
        organization=user.organization,
        workspace=workspace,
    )

    def _run(status, metadata):
        return TestExecution.objects.create(
            run_test=run_test,
            agent_definition=agent,
            agent_version=agent_version,
            status=status,
            execution_metadata=metadata,
        )

    statuses = TestExecution.ExecutionStatus
    recorded = _run(
        statuses.FAILED, {"status_reason": "timed_out", "notes": "x" * 4096}
    )
    run_limit = _run(
        statuses.FAILED,
        {NATIVE_RUN_BUDGET_KEY: {"limit_reached_at": "2026-12-19T00:00:00Z"}},
    )
    org_limit = _run(
        statuses.FAILED,
        {
            NATIVE_RUN_BUDGET_KEY: {
                "usage_limit": {"allowed": False, "error_code": "ORG_LIMIT"}
            }
        },
    )
    check_failed = _run(
        statuses.CANCELLED,
        {
            NATIVE_RUN_BUDGET_KEY: {
                "usage_limit": {"allowed": False, "error_code": "usage_check_failed"}
            }
        },
    )
    no_reason = _run(statuses.FAILED, {"unrelated": True})
    no_metadata = _run(statuses.CANCELLED, {})
    completed = _run(statuses.COMPLETED, {"status_reason": "timed_out"})

    # The page the runs filter index polls.
    url = f"/simulate/run-tests/{run_test.id}/executions/"
    resp = auth_client.get(url, {"page": 1, "limit": 500, "summary": "true"})
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body["count"] == 7
    assert body["total_pages"] == 1
    rows = {row["id"]: row for row in body["results"]}
    assert len(rows) == 7

    for row in rows.values():
        assert _SUMMARY_ROW_KEYS.issubset(row.keys())
        assert row["agent_version"] == agent_version.version_name

    assert rows[str(recorded.id)]["status_reason"] == "timed_out"
    assert rows[str(run_limit.id)]["status_reason"] == "usage_limit"
    assert rows[str(org_limit.id)]["status_reason"] == "usage_limit"
    assert rows[str(check_failed.id)]["status_reason"] == "platform_error"
    assert rows[str(no_reason.id)]["status_reason"] is None
    assert rows[str(no_metadata.id)]["status_reason"] is None
    assert rows[str(completed.id)]["status_reason"] is None
    assert rows[str(completed.id)]["status"] == "Completed"

    # The targeted refresh of older active runs omits summary and passes ids.
    targeted = auth_client.get(
        url, {"page": 1, "limit": 2, "ids": f"{recorded.id},{run_limit.id}"}
    )
    assert targeted.status_code == 200, targeted.content
    targeted_rows = {row["id"]: row for row in targeted.json()["results"]}
    assert set(targeted_rows) == {str(recorded.id), str(run_limit.id)}
    assert targeted_rows[str(recorded.id)]["status_reason"] == "timed_out"
    assert targeted_rows[str(run_limit.id)]["status_reason"] == "usage_limit"
