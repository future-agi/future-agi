"""Unit tests for durable finalize retry policy, completed-run preservation, and
Temporal replay patch compatibility in SimulationRunnerWorkflow."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

from simulate.temporal.retry_policies import DB_RETRY_POLICY, FINALIZE_DB_RETRY_POLICY
from simulate.temporal.types.hosted_runner import (
    BuildRunnerJobOutput,
    RunHostedJobOutput,
    SimulationRunnerInput,
)
from simulate.temporal.workflows import simulation_runner_workflow as wf_mod
from simulate.temporal.workflows.simulation_runner_workflow import (
    DURABLE_FINALIZE_PATCH,
    FINALIZE_SCHEDULE_TO_CLOSE_TIMEOUT,
    SimulationRunnerWorkflow,
)


def _sample_input() -> SimulationRunnerInput:
    return SimulationRunnerInput(
        test_execution_id="exec-123",
        run_test_id="rt-456",
        scenario_ids=["s-1"],
        mode="chat",
        org_id="org-1",
    )


def _build_job_output() -> BuildRunnerJobOutput:
    return BuildRunnerJobOutput(
        job_id="job-1",
        run_id="run-1",
        mode="chat",
        job_json="{}",
        run_seconds=120,
    )


def _completed_outcome() -> RunHostedJobOutput:
    return RunHostedJobOutput(
        phase="completed",
        return_code=0,
        submission_status="submitted",
        report_hash="sha256:abc",
    )


def test_finalize_db_retry_policy_has_unbounded_attempts_and_bounded_backoff():
    assert FINALIZE_DB_RETRY_POLICY.maximum_attempts == 0
    assert FINALIZE_DB_RETRY_POLICY.initial_interval == timedelta(seconds=2)
    assert FINALIZE_DB_RETRY_POLICY.maximum_interval == timedelta(minutes=2)
    assert FINALIZE_DB_RETRY_POLICY.backoff_coefficient == 2.0
    assert FINALIZE_SCHEDULE_TO_CLOSE_TIMEOUT == timedelta(hours=1)
    for err_name in (
        "ValueError",
        "ModelNotInCatalog",
        "MissingProviderKeyError",
        "ValidationError",
        "HostedRunnerBuildError",
    ):
        assert err_name in (FINALIZE_DB_RETRY_POLICY.non_retryable_error_types or [])


def test_completed_run_uses_durable_finalize_policy_and_hour_schedule_to_close(
    monkeypatch,
):
    finalize_calls: list[tuple[object, dict]] = []

    async def fake_execute_activity(name, arg, **kwargs):
        if name == "build_runner_job":
            return _build_job_output()
        if name == "run_hosted_sdk_job":
            return _completed_outcome()
        if name == "finalize_hosted_execution":
            finalize_calls.append((arg, kwargs))
            return "COMPLETED"
        raise AssertionError(f"unexpected activity: {name}")

    def fake_patched(patch_id: str) -> bool:
        return patch_id == DURABLE_FINALIZE_PATCH

    monkeypatch.setattr(wf_mod.workflow, "execute_activity", fake_execute_activity)
    monkeypatch.setattr(wf_mod.workflow, "patched", fake_patched)
    monkeypatch.setattr(
        wf_mod.workflow,
        "logger",
        SimpleNamespace(warning=lambda *a, **k: None, error=lambda *a, **k: None),
    )

    out = asyncio.run(SimulationRunnerWorkflow().run(_sample_input()))
    assert out.status == "COMPLETED"
    assert len(finalize_calls) == 1
    arg, kwargs = finalize_calls[0]
    assert arg.job_phase == "completed"
    assert kwargs["retry_policy"] is FINALIZE_DB_RETRY_POLICY
    assert kwargs["schedule_to_close_timeout"] == timedelta(hours=1)
    assert kwargs["start_to_close_timeout"] == timedelta(minutes=2)


def test_completed_run_never_downgrades_to_failed_when_finalize_errors(monkeypatch):
    finalize_calls: list[tuple[object, dict]] = []

    async def fake_execute_activity(name, arg, **kwargs):
        if name == "build_runner_job":
            return _build_job_output()
        if name == "run_hosted_sdk_job":
            return _completed_outcome()
        if name == "finalize_hosted_execution":
            finalize_calls.append((arg, kwargs))
            raise RuntimeError("transient database blip")
        raise AssertionError(f"unexpected activity: {name}")

    def fake_patched(patch_id: str) -> bool:
        return patch_id == DURABLE_FINALIZE_PATCH

    monkeypatch.setattr(wf_mod.workflow, "execute_activity", fake_execute_activity)
    monkeypatch.setattr(wf_mod.workflow, "patched", fake_patched)
    monkeypatch.setattr(
        wf_mod.workflow,
        "logger",
        SimpleNamespace(warning=lambda *a, **k: None, error=lambda *a, **k: None),
    )

    out = asyncio.run(SimulationRunnerWorkflow().run(_sample_input()))
    assert out.status == "COMPLETED"
    assert out.job_phase == "completed"
    assert out.submission_status == "submitted"
    assert out.report_hash == "sha256:abc"
    assert len(finalize_calls) == 1
    assert finalize_calls[0][0].job_phase == "completed"


def test_failed_child_run_still_finalizes_failed_with_durable_policy(monkeypatch):
    finalize_calls: list[tuple[object, dict]] = []

    async def fake_execute_activity(name, arg, **kwargs):
        if name == "build_runner_job":
            return _build_job_output()
        if name == "run_hosted_sdk_job":
            raise RuntimeError("runner crashed")
        if name == "finalize_hosted_execution":
            finalize_calls.append((arg, kwargs))
            return "FAILED"
        raise AssertionError(f"unexpected activity: {name}")

    def fake_patched(patch_id: str) -> bool:
        return patch_id == DURABLE_FINALIZE_PATCH

    monkeypatch.setattr(wf_mod.workflow, "execute_activity", fake_execute_activity)
    monkeypatch.setattr(wf_mod.workflow, "patched", fake_patched)
    monkeypatch.setattr(
        wf_mod.workflow,
        "logger",
        SimpleNamespace(warning=lambda *a, **k: None, error=lambda *a, **k: None),
    )

    out = asyncio.run(SimulationRunnerWorkflow().run(_sample_input()))
    assert out.status == "FAILED"
    assert len(finalize_calls) == 1
    arg, kwargs = finalize_calls[0]
    assert arg.job_phase == "failed"
    assert kwargs["retry_policy"] is FINALIZE_DB_RETRY_POLICY
    assert kwargs["schedule_to_close_timeout"] == timedelta(hours=1)


def test_cancelled_run_finalizes_cancelled_with_durable_policy(monkeypatch):
    finalize_calls: list[tuple[object, dict]] = []

    async def fake_execute_activity(name, arg, **kwargs):
        if name == "build_runner_job":
            return _build_job_output()
        if name == "run_hosted_sdk_job":
            raise asyncio.CancelledError()
        if name == "finalize_hosted_execution":
            finalize_calls.append((arg, kwargs))
            return "CANCELLED"
        raise AssertionError(f"unexpected activity: {name}")

    def fake_patched(patch_id: str) -> bool:
        return patch_id == DURABLE_FINALIZE_PATCH

    monkeypatch.setattr(wf_mod.workflow, "execute_activity", fake_execute_activity)
    monkeypatch.setattr(wf_mod.workflow, "patched", fake_patched)
    monkeypatch.setattr(
        wf_mod.workflow,
        "logger",
        SimpleNamespace(warning=lambda *a, **k: None, error=lambda *a, **k: None),
    )

    out = asyncio.run(SimulationRunnerWorkflow().run(_sample_input()))
    assert out.status == "CANCELLED"
    assert len(finalize_calls) == 1
    arg, kwargs = finalize_calls[0]
    assert arg.job_phase == "cancelled"
    assert kwargs["retry_policy"] is FINALIZE_DB_RETRY_POLICY
    assert kwargs["schedule_to_close_timeout"] == timedelta(hours=1)


def test_pre_patch_replay_preserves_legacy_db_retry_policy_and_command_sequence(
    monkeypatch,
):
    finalize_calls: list[tuple[object, dict]] = []

    async def fake_execute_activity(name, arg, **kwargs):
        if name == "build_runner_job":
            return _build_job_output()
        if name == "run_hosted_sdk_job":
            return _completed_outcome()
        if name == "finalize_hosted_execution":
            finalize_calls.append((arg, kwargs))
            if arg.job_phase == "completed":
                raise RuntimeError("pre-patch finalize failure")
            return "FAILED"
        raise AssertionError(f"unexpected activity: {name}")

    monkeypatch.setattr(wf_mod.workflow, "execute_activity", fake_execute_activity)
    monkeypatch.setattr(wf_mod.workflow, "patched", lambda _patch_id: False)
    monkeypatch.setattr(
        wf_mod.workflow,
        "logger",
        SimpleNamespace(warning=lambda *a, **k: None, error=lambda *a, **k: None),
    )

    out = asyncio.run(SimulationRunnerWorkflow().run(_sample_input()))
    assert out.status == "FAILED"
    assert [arg.job_phase for arg, _ in finalize_calls] == ["completed", "failed"]
    for _, kwargs in finalize_calls:
        assert kwargs["retry_policy"] is DB_RETRY_POLICY
        assert "schedule_to_close_timeout" not in kwargs
