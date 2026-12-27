from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from simulate.temporal.retry_policies import (
    HOSTED_RUNNER_RETRY_POLICY,
    NO_RETRY_POLICY,
)
from simulate.temporal.types.hosted_runner import (
    BuildRunnerJobOutput,
    RunHostedJobOutput,
    SimulationRunnerInput,
)
from simulate.temporal.workflows import simulation_runner_workflow as wf_mod
from simulate.temporal.workflows.simulation_runner_workflow import (
    RESUMABLE_RUNNER_PATCH,
    SimulationRunnerWorkflow,
)


def _sample_input() -> SimulationRunnerInput:
    return SimulationRunnerInput(
        test_execution_id="exec-1",
        run_test_id="rt-1",
        scenario_ids=["sc-1"],
        mode="chat",
        simulator_id=None,
        call_execution_ids=None,
        org_id="org-1",
    )


def _build_output() -> BuildRunnerJobOutput:
    return BuildRunnerJobOutput(
        job_id="job-1",
        run_id="run-1",
        mode="chat",
        job_json="{}",
        run_seconds=300,
    )


def _completed_output() -> RunHostedJobOutput:
    return RunHostedJobOutput(
        phase="completed",
        return_code=0,
        submission_status="submitted",
        report_hash="abc",
    )


@pytest.mark.unit
def test_hosted_runner_retry_policy_bounds_retries_and_excludes_permanent_errors():
    assert HOSTED_RUNNER_RETRY_POLICY.maximum_attempts == 3
    assert HOSTED_RUNNER_RETRY_POLICY.initial_interval == timedelta(seconds=5)
    assert HOSTED_RUNNER_RETRY_POLICY.maximum_interval == timedelta(seconds=30)
    non_retryable = set(HOSTED_RUNNER_RETRY_POLICY.non_retryable_error_types or ())
    assert "hosted_run_budget_missing" in non_retryable
    assert "did_lease_required" in non_retryable


@pytest.mark.unit
def test_resumable_runner_patch_uses_hosted_runner_retry_policy(monkeypatch):
    run_calls: list[dict] = []

    async def fake_execute_activity(name, arg, **kwargs):
        if name == "build_runner_job":
            return _build_output()
        if name == "run_hosted_sdk_job":
            run_calls.append(kwargs)
            return _completed_output()
        if name == "finalize_hosted_execution":
            return "COMPLETED"
        raise AssertionError(f"unexpected activity: {name}")

    monkeypatch.setattr(wf_mod.workflow, "execute_activity", fake_execute_activity)
    monkeypatch.setattr(
        wf_mod.workflow,
        "patched",
        lambda patch_id: patch_id == RESUMABLE_RUNNER_PATCH,
    )
    monkeypatch.setattr(
        wf_mod.workflow,
        "logger",
        SimpleNamespace(warning=lambda *a, **k: None, error=lambda *a, **k: None),
    )

    out = asyncio.run(SimulationRunnerWorkflow().run(_sample_input()))
    assert out.status == "COMPLETED"
    assert len(run_calls) == 1
    assert run_calls[0]["retry_policy"] is HOSTED_RUNNER_RETRY_POLICY


@pytest.mark.unit
def test_pre_patch_replay_keeps_no_retry_policy(monkeypatch):
    run_calls: list[dict] = []

    async def fake_execute_activity(name, arg, **kwargs):
        if name == "build_runner_job":
            return _build_output()
        if name == "run_hosted_sdk_job":
            run_calls.append(kwargs)
            return _completed_output()
        if name == "finalize_hosted_execution":
            return "COMPLETED"
        raise AssertionError(f"unexpected activity: {name}")

    monkeypatch.setattr(wf_mod.workflow, "execute_activity", fake_execute_activity)
    monkeypatch.setattr(wf_mod.workflow, "patched", lambda _patch_id: False)
    monkeypatch.setattr(
        wf_mod.workflow,
        "logger",
        SimpleNamespace(warning=lambda *a, **k: None, error=lambda *a, **k: None),
    )

    out = asyncio.run(SimulationRunnerWorkflow().run(_sample_input()))
    assert out.status == "COMPLETED"
    assert len(run_calls) == 1
    assert run_calls[0]["retry_policy"] is NO_RETRY_POLICY
