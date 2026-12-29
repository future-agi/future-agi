"""Unit tests for debounced chat-monitor rollup and hosted runner disk cleanup."""

from __future__ import annotations

import asyncio
import json
import os
import time
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from simulate.models import (
    AgentDefinition,
    CallExecution,
    RunTest,
    Scenarios,
    SimulatorAgent,
    TestExecution,
)
from simulate.services.alk_simulate_ingestion import _roll_up_external_execution
from simulate.tasks.chat_sim import (
    _chat_monitor_pending_key,
    enqueue_monitor_test_execution_for_chat,
    monitor_test_execution_for_chat,
)
from simulate.temporal.activities import hosted_runner as hr
from simulate.temporal.types.hosted_runner import RunHostedJobInput


class _FakeStdout:
    def __init__(self, lines: list[bytes]) -> None:
        self._iter = iter(lines)

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration from None


class _FakeProc:
    def __init__(self, lines: list[bytes], returncode: int = 0) -> None:
        self.stdout = _FakeStdout(lines)
        self.returncode = returncode
        self.pid = 4242

    async def wait(self) -> int:
        return self.returncode


@pytest.fixture
def sim_execution(db):
    org = Organization.objects.create(name="Monitor Test Org")
    ws = Workspace.objects.create(name="Monitor Test WS", organization=org)
    agent = AgentDefinition.objects.create(
        agent_name="Monitor Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="+1234567890",
        inbound=True,
        description="Monitor test agent",
        organization=org,
        workspace=ws,
        languages=["en"],
    )
    sim_agent = SimulatorAgent.objects.create(
        name="Monitor Simulator",
        prompt="Helpful simulator",
        organization=org,
        workspace=ws,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4-turbo",
    )
    scenario = Scenarios.objects.create(
        name="Monitor Scenario",
        description="Monitor test scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=org,
        workspace=ws,
        agent_definition=agent,
        simulator_agent=sim_agent,
    )
    run_test = RunTest.objects.create(
        name="Monitor RunTest",
        organization=org,
        workspace=ws,
        agent_definition=agent,
        simulator_agent=sim_agent,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
    )
    return execution, scenario


@pytest.mark.django_db
class TestDebouncedChatMonitor:
    def test_debounces_repeated_non_terminal_enqueues_and_clears_on_run(
        self, sim_execution
    ):
        execution, scenario = sim_execution
        exec_id = str(execution.id)
        cache.delete(_chat_monitor_pending_key(exec_id))

        with patch(
            "simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"
        ) as mock_apply:
            assert enqueue_monitor_test_execution_for_chat(exec_id, force=False) is True
            assert (
                enqueue_monitor_test_execution_for_chat(exec_id, force=False) is False
            )
            assert (
                enqueue_monitor_test_execution_for_chat(exec_id, force=False) is False
            )
            assert mock_apply.call_count == 1

            # Running the monitor clears the pending debounce key.
            CallExecution.objects.create(
                test_execution=execution,
                scenario=scenario,
                status=CallExecution.CallStatus.ONGOING,
            )
            monitor_test_execution_for_chat(exec_id)

            assert enqueue_monitor_test_execution_for_chat(exec_id, force=False) is True
            assert mock_apply.call_count == 2

        cache.delete(_chat_monitor_pending_key(exec_id))

    def test_force_dispatches_terminal_rollup_during_debounce_window(
        self, sim_execution
    ):
        execution, _scenario = sim_execution
        exec_id = str(execution.id)
        cache.delete(_chat_monitor_pending_key(exec_id))

        with patch(
            "simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"
        ) as mock_apply:
            assert enqueue_monitor_test_execution_for_chat(exec_id, force=False) is True
            assert (
                enqueue_monitor_test_execution_for_chat(exec_id, force=False) is False
            )
            # Terminal call forces a dispatch even within the debounce window.
            assert enqueue_monitor_test_execution_for_chat(exec_id, force=True) is True
            assert mock_apply.call_count == 2

        cache.delete(_chat_monitor_pending_key(exec_id))

    def test_debounce_fails_open_when_cache_raises(self, sim_execution):
        execution, _scenario = sim_execution
        exec_id = str(execution.id)
        with (
            patch(
                "simulate.tasks.chat_sim.cache.add",
                side_effect=RuntimeError("redis down"),
            ),
            patch(
                "simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"
            ) as mock_apply,
        ):
            assert enqueue_monitor_test_execution_for_chat(exec_id, force=False) is True
            assert mock_apply.call_count == 1

    def test_monitor_uses_sql_aggregate_without_hydrating_call_metadata(
        self, sim_execution
    ):
        execution, scenario = sim_execution
        for i in range(10):
            CallExecution.objects.create(
                test_execution=execution,
                scenario=scenario,
                status=CallExecution.CallStatus.COMPLETED,
                call_metadata={"large_blob": "x" * 2048, "idx": i},
            )
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.ONGOING,
            call_metadata={"large_blob": "y" * 2048},
        )

        with CaptureQueriesContext(connection) as ctx:
            monitor_test_execution_for_chat._original_func(str(execution.id))

        call_queries = [
            q["sql"]
            for q in ctx.captured_queries
            if "call_execution" in q["sql"].lower()
        ]
        assert len(call_queries) == 1
        assert "COUNT(" in call_queries[0].upper()
        assert "call_metadata" not in call_queries[0].lower()

    def test_roll_up_external_execution_returns_terminal_flag(self, sim_execution):
        execution, scenario = sim_execution
        c1 = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
        )
        c2 = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.PENDING,
        )
        assert _roll_up_external_execution(execution.id) is False

        c2.status = CallExecution.CallStatus.COMPLETED
        c2.save(update_fields=["status"])
        with patch("simulate.services.alk_simulate_ingestion.settle_run_after_commit"):
            assert _roll_up_external_execution(execution.id) is True
        execution.refresh_from_db()
        assert execution.status == TestExecution.ExecutionStatus.EVALUATING
        assert c1.status == CallExecution.CallStatus.COMPLETED


class TestHostedRunnerDiskCleanup:
    def _chat_job(self) -> dict:
        return {
            "job_id": "job-clean",
            "mode": "chat",
            "metadata": {"run_id": "run-clean"},
            "sink": {
                "url": "https://example.invalid/submit",
                "auth_purpose": "api_key",
            },
        }

    def test_successful_run_removes_both_work_dir_and_run_root(
        self, monkeypatch, tmp_path
    ):
        runs_base = tmp_path / "alk-runner-runs"
        scratch_dir = tmp_path / "alk-runner-scratch"
        scratch_dir.mkdir()
        monkeypatch.setenv("ALK_RUNNER_RUN_ROOT", str(runs_base))
        monkeypatch.setenv("FI_API_KEY", "test-key")
        monkeypatch.setattr(hr.tempfile, "mkdtemp", lambda *a, **k: str(scratch_dir))
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)

        async def _fake_exec(*args, **kwargs):
            # Simulate the SDK child writing artifacts into FI_RUN_ROOT.
            run_root = kwargs["env"]["FI_RUN_ROOT"]
            with open(os.path.join(run_root, "report.json"), "w") as f:
                f.write('{"ok": true}')
            return _FakeProc(
                [b'{"phase": "completed", "submission_status": "ok"}\n'], 0
            )

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)

        inp = RunHostedJobInput(
            job_id="job-clean",
            run_id="run-clean",
            mode="chat",
            job_json=json.dumps(self._chat_job()),
            run_seconds=60,
        )
        out = asyncio.run(hr.run_hosted_sdk_job(inp))
        assert out.return_code == 0
        assert not scratch_dir.exists()
        assert not (runs_base / "job-clean").exists()

    def test_failed_run_preserves_run_root_cleans_scratch_and_sweeps_stale(
        self, monkeypatch, tmp_path
    ):
        runs_base = tmp_path / "alk-runner-runs"
        stale_dir = runs_base / "job-stale"
        stale_dir.mkdir(parents=True)
        stale_file = stale_dir / "events.jsonl"
        stale_file.write_text("old-event\n")
        old_ts = time.time() - (48 * 3600)
        os.utime(stale_file, (old_ts, old_ts))
        os.utime(stale_dir, (old_ts, old_ts))

        scratch_dir = tmp_path / "alk-runner-scratch-fail"
        scratch_dir.mkdir()
        monkeypatch.setenv("ALK_RUNNER_RUN_ROOT", str(runs_base))
        monkeypatch.setenv("FI_API_KEY", "test-key")
        monkeypatch.setattr(hr.tempfile, "mkdtemp", lambda *a, **k: str(scratch_dir))
        monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(hr.activity, "logger", MagicMock())

        async def _fake_exec(*args, **kwargs):
            run_root = kwargs["env"]["FI_RUN_ROOT"]
            with open(os.path.join(run_root, "crash.log"), "w") as f:
                f.write("traceback")
            return _FakeProc([b'{"phase": "failed"}\n'], 1)

        monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)

        inp = RunHostedJobInput(
            job_id="job-fail",
            run_id="run-fail",
            mode="chat",
            job_json=json.dumps(self._chat_job()),
            run_seconds=60,
        )
        out = asyncio.run(hr.run_hosted_sdk_job(inp))
        assert out.return_code == 1
        assert not scratch_dir.exists()
        assert (runs_base / "job-fail" / "crash.log").exists()
        assert not stale_dir.exists()

    def test_sweep_run_roots_enforces_age_count_byte_caps_and_excludes_active(
        self, tmp_path
    ):
        base = tmp_path / "runs"
        base.mkdir()
        now = 1_700_000_000.0

        def _make_dir(name: str, age_s: float, size_bytes: int) -> None:
            d = base / name
            d.mkdir()
            f = d / "payload.bin"
            f.write_bytes(b"a" * size_bytes)
            ts = now - age_s
            os.utime(f, (ts, ts))
            os.utime(d, (ts, ts))

        _make_dir("expired", age_s=500, size_bytes=10)
        _make_dir("active-old", age_s=1000, size_bytes=500)
        _make_dir("oldest-valid", age_s=100, size_bytes=100)
        _make_dir("middle-valid", age_s=50, size_bytes=100)
        _make_dir("newest-valid", age_s=10, size_bytes=100)

        removed = hr._sweep_run_roots(
            str(base),
            exclude={"active-old"},
            now=now,
            max_age_seconds=300,
            max_bytes=150,
            max_dirs=2,
        )
        # expired removed by age; oldest-valid & middle-valid removed by 150-byte cap.
        assert removed == 3
        assert not (base / "expired").exists()
        assert not (base / "oldest-valid").exists()
        assert not (base / "middle-valid").exists()
        assert (base / "newest-valid").exists()
        assert (base / "active-old").exists()
