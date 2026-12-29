"""Tests for out-of-band offloading of large hosted-runner job payloads."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from unittest.mock import AsyncMock

import pytest
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from simulate.temporal.activities import hosted_runner as hr
from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.hosted_runner import (
    AcquireRunnerSlotInput,
    AcquireRunnerSlotOutput,
    BuildRunnerJobInput,
    BuildRunnerJobOutput,
    FinalizeRunnerInput,
    ReleaseRunnerSlotInput,
    RunHostedJobInput,
    RunHostedJobOutput,
    SimulationRunnerInput,
)
from simulate.temporal.workflows.simulation_runner_workflow import (
    SimulationRunnerWorkflow,
)


def _large_text_heavy_job(num_cases: int = 120, chars_per_case: int = 20_000) -> dict:
    """Build a >2 MB StartRunnerJob dict representative of a large dataset run."""
    return {
        "job_id": "job-large-001",
        "mode": "chat",
        "metadata": {"run_id": "run-large-001"},
        "spec": {
            "cases": [
                {
                    "id": f"case-{idx}",
                    "prompt": f"Row {idx}: " + ("A" * chars_per_case),
                    "expected": "B" * 256,
                }
                for idx in range(num_cases)
            ],
            "target": {"secret_refs": {}},
        },
        "sink": {"api_url": "http://localhost:8000", "secret_refs": {}},
    }


def test_build_runner_job_offloads_large_payload_to_private_storage(monkeypatch):
    large_job = _large_text_heavy_job()
    raw_size = len(json.dumps(large_job).encode("utf-8"))
    assert raw_size > 2 * 1024 * 1024

    stored: dict[str, tuple[bytes, str]] = {}

    def fake_put_private(key: str, body: bytes, content_type: str) -> None:
        stored[key] = (body, content_type)

    async def fake_run_db(fn, *args, **kwargs):
        return large_job

    import simulate.services.harness_storage as hs

    monkeypatch.setattr(hr, "_run_db", fake_run_db)
    monkeypatch.setattr(hs, "put_private", fake_put_private)

    inp = BuildRunnerJobInput(
        test_execution_id="exec-large-1",
        run_test_id="rt-large-1",
        scenario_ids=["s1"],
        mode="chat",
    )
    out = asyncio.run(hr.build_runner_job(inp))

    assert out.job_json == ""
    assert out.job_storage_key is not None
    assert out.job_storage_key.startswith("harness-bundles/hosted-runner-jobs/")
    assert out.job_storage_key in stored

    body, content_type = stored[out.job_storage_key]
    assert content_type == "application/json"
    assert json.loads(body.decode("utf-8")) == large_job

    wire_bytes = len(json.dumps(dataclasses.asdict(out)).encode("utf-8"))
    assert wire_bytes < 4096


def test_build_runner_job_keeps_small_payload_inline(monkeypatch):
    small_job = {
        "job_id": "job-small-001",
        "mode": "chat",
        "metadata": {"run_id": "run-small-001"},
        "spec": {
            "cases": [{"id": "case-1", "prompt": "hi"}],
            "target": {"secret_refs": {}},
        },
        "sink": {"api_url": "http://localhost:8000", "secret_refs": {}},
    }

    called = False

    def fail_put_private(key: str, body: bytes, content_type: str) -> None:
        nonlocal called
        called = True
        raise AssertionError("put_private should not be called for small jobs")

    async def fake_run_db(fn, *args, **kwargs):
        return small_job

    import simulate.services.harness_storage as hs

    monkeypatch.setattr(hr, "_run_db", fake_run_db)
    monkeypatch.setattr(hs, "put_private", fail_put_private)

    inp = BuildRunnerJobInput(
        test_execution_id="exec-small-1",
        run_test_id="rt-small-1",
        scenario_ids=["s1"],
        mode="chat",
    )
    out = asyncio.run(hr.build_runner_job(inp))

    assert not called
    assert out.job_storage_key is None
    assert json.loads(out.job_json) == small_job


def test_load_runner_job_payload_resolves_offloaded_key_and_legacy_inline_json(
    monkeypatch,
):
    large_job = _large_text_heavy_job()
    encoded = json.dumps(large_job).encode("utf-8")
    storage_key = (
        "harness-bundles/hosted-runner-jobs/exec-1/job-large-001-deadbeef.json"
    )

    import simulate.services.harness_storage as hs

    def fake_read_private(key: str) -> bytes:
        if key != storage_key:
            raise KeyError(key)
        return encoded

    monkeypatch.setattr(hs, "read_private", fake_read_private)

    offloaded_input = RunHostedJobInput(
        job_id="job-large-001",
        run_id="run-large-001",
        mode="chat",
        job_json="",
        run_seconds=300,
        job_storage_key=storage_key,
    )
    assert asyncio.run(hr._load_runner_job_payload(offloaded_input)) == large_job

    legacy_job = {"job_id": "job-legacy-001", "mode": "chat", "spec": {"cases": []}}
    legacy_input = RunHostedJobInput(
        job_id="job-legacy-001",
        run_id="run-legacy-001",
        mode="chat",
        job_json=json.dumps(legacy_job),
        run_seconds=300,
    )
    assert legacy_input.job_storage_key is None
    assert asyncio.run(hr._load_runner_job_payload(legacy_input)) == legacy_job


def test_load_runner_job_payload_rejects_unscoped_storage_key():
    for bad_key in (
        "uploads/not-a-runner-job.json",
        "harness-bundles/hosted-runner-jobs/../other.json",
    ):
        bad_input = RunHostedJobInput(
            job_id="job-bad-001",
            run_id="run-bad-001",
            mode="chat",
            job_json="",
            run_seconds=300,
            job_storage_key=bad_key,
        )
        with pytest.raises(ApplicationError) as exc_info:
            asyncio.run(hr._load_runner_job_payload(bad_input))
        assert exc_info.value.non_retryable is True


def test_simulation_runner_workflow_forwards_job_storage_key():
    expected_key = "harness-bundles/hosted-runner-jobs/exec-wf-1/job-wf-1-abcdef01.json"
    received_inputs: list[RunHostedJobInput] = []

    @activity.defn(name="build_runner_job")
    async def stub_build(input: BuildRunnerJobInput) -> BuildRunnerJobOutput:
        return BuildRunnerJobOutput(
            job_id="job-wf-1",
            run_id="run-wf-1",
            mode="chat",
            job_json="",
            run_seconds=300,
            job_storage_key=expected_key,
        )

    @activity.defn(name="acquire_hosted_runner_slot")
    async def stub_acquire(input: AcquireRunnerSlotInput) -> AcquireRunnerSlotOutput:
        return AcquireRunnerSlotOutput(admitted=True)

    @activity.defn(name="release_hosted_runner_slot")
    async def stub_release(input: ReleaseRunnerSlotInput) -> None:
        return None

    @activity.defn(name="run_hosted_sdk_job")
    async def stub_run(input: RunHostedJobInput) -> RunHostedJobOutput:
        received_inputs.append(input)
        return RunHostedJobOutput(
            phase="completed",
            return_code=0,
            submission_status="submitted",
        )

    @activity.defn(name="finalize_hosted_execution")
    async def stub_finalize(input: FinalizeRunnerInput) -> None:
        return None

    async def _run_wf():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=QUEUE_RUNNER,
                workflows=[SimulationRunnerWorkflow],
                workflow_runner=UnsandboxedWorkflowRunner(),
                activities=[
                    stub_build,
                    stub_acquire,
                    stub_release,
                    stub_run,
                    stub_finalize,
                ],
            ):
                return await env.client.execute_workflow(
                    SimulationRunnerWorkflow.run,
                    SimulationRunnerInput(
                        test_execution_id="exec-wf-1",
                        run_test_id="rt-wf-1",
                        org_id="org-1",
                        scenario_ids=["s1"],
                        mode="chat",
                    ),
                    id="wf-offload-test-1",
                    task_queue=QUEUE_RUNNER,
                )

    result = asyncio.run(_run_wf())
    assert result.status == "COMPLETED"
    assert len(received_inputs) == 1
    forwarded = received_inputs[0]
    assert forwarded.job_json == ""
    assert forwarded.job_storage_key == expected_key
    wire_bytes = len(json.dumps(dataclasses.asdict(forwarded)).encode("utf-8"))
    assert wire_bytes < 4096


def test_run_hosted_sdk_job_preserves_offloaded_key_on_worker_busy_and_cleans_up_after_run(
    monkeypatch,
    tmp_path,
):
    storage_key = (
        "harness-bundles/hosted-runner-jobs/exec-busy-1/job-busy-1-12345678.json"
    )
    job = {
        "job_id": "job-busy-1",
        "mode": "chat",
        "metadata": {"run_id": "run-busy-1"},
        "spec": {"cases": [{"id": "c1"}], "target": {"secret_refs": {}}},
        "sink": {"api_url": "http://localhost:8000", "secret_refs": {}},
    }
    encoded = json.dumps(job).encode("utf-8")
    removed: list[str] = []

    import simulate.services.harness_storage as hs

    monkeypatch.setattr(hs, "read_private", lambda key: encoded)
    monkeypatch.setattr(hs, "remove_private", lambda key: removed.append(key))
    monkeypatch.setattr(hr, "_try_acquire_child_slot", AsyncMock(return_value=False))

    inp = RunHostedJobInput(
        job_id="job-busy-1",
        run_id="run-busy-1",
        mode="chat",
        job_json="",
        run_seconds=300,
        requeue_on_busy=True,
        job_storage_key=storage_key,
    )
    busy_out = asyncio.run(hr.run_hosted_sdk_job(inp))
    assert busy_out.phase == "worker_busy"
    assert removed == []

    sem = asyncio.Semaphore(1)
    monkeypatch.setattr(hr, "_child_semaphore", sem)

    async def _acquire_ok() -> bool:
        await sem.acquire()
        return True

    monkeypatch.setattr(hr, "_try_acquire_child_slot", _acquire_ok)

    written_jobs: list[dict] = []

    class _FakeProc:
        returncode = 0

        def __init__(self):
            self.stdout = asyncio.StreamReader()
            self.stdout.feed_data(
                (
                    json.dumps({"phase": "completed", "submission_status": "submitted"})
                    + "\n"
                ).encode("utf-8")
            )
            self.stdout.feed_eof()
            self.stderr = None

        async def wait(self):
            return 0

    async def fake_create_subprocess_exec(*cmd, **kwargs):
        job_file = cmd[3]
        status_file = cmd[cmd.index("--status-file") + 1]
        with open(job_file, encoding="utf-8") as fh:
            written_jobs.append(json.load(fh))
        with open(status_file, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps({"phase": "completed", "submission_status": "submitted"})
                + "\n"
            )
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(hr, "_runs_base", lambda: str(tmp_path / "runs"))
    monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **kw: None)

    done_out = asyncio.run(hr.run_hosted_sdk_job(inp))
    assert done_out.phase == "completed"
    assert len(written_jobs) == 1
    assert written_jobs[0]["job_id"] == "job-busy-1"
    assert removed == [storage_key]


def test_run_hosted_sdk_job_preserves_offloaded_key_on_cancellation(
    monkeypatch,
    tmp_path,
):
    storage_key = (
        "harness-bundles/hosted-runner-jobs/exec-cancel-1/job-cancel-1-abcdef12.json"
    )
    job = {
        "job_id": "job-cancel-1",
        "mode": "chat",
        "metadata": {"run_id": "run-cancel-1"},
        "spec": {"cases": [{"id": "c1"}], "target": {"secret_refs": {}}},
        "sink": {"api_url": "http://localhost:8000", "secret_refs": {}},
    }
    encoded = json.dumps(job).encode("utf-8")
    removed: list[str] = []

    import simulate.services.harness_storage as hs

    monkeypatch.setattr(hs, "read_private", lambda key: encoded)
    monkeypatch.setattr(hs, "remove_private", lambda key: removed.append(key))

    sem = asyncio.Semaphore(1)
    monkeypatch.setattr(hr, "_child_semaphore", sem)

    async def _acquire_ok() -> bool:
        await sem.acquire()
        return True

    monkeypatch.setattr(hr, "_try_acquire_child_slot", _acquire_ok)
    monkeypatch.setattr(hr, "_runs_base", lambda: str(tmp_path / "runs"))

    async def cancel_subprocess(*cmd, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", cancel_subprocess)

    inp = RunHostedJobInput(
        job_id="job-cancel-1",
        run_id="run-cancel-1",
        mode="chat",
        job_json="",
        run_seconds=300,
        requeue_on_busy=True,
        job_storage_key=storage_key,
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(hr.run_hosted_sdk_job(inp))

    assert removed == []
