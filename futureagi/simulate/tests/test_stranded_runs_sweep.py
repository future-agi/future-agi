"""Unit tests for sweeping simulate runs stranded by worker or database loss.

Covers mid-run worker termination, database-loss finalization gaps, long live
runs, start grace, transient Temporal outages, race-safe terminal guards,
Temporal liveness helpers, and schedule/registry wiring. Runs cleanly both
under standalone unit pytest (-p no:django) and full Django pytest.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


def _load_module_by_path(name: str, rel_path: str):
    path = ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ast_function(rel_path: str, func_name: str, namespace: dict):
    path = ROOT / rel_path
    tree = ast.parse(path.read_text())
    fn = next(
        (
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == func_name
        ),
        None,
    )
    assert fn is not None, f"{func_name} not found in {rel_path}"
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[func_name]


@dataclass
class _FakeRow:
    id: str
    status: str
    created_at: datetime
    updated_at: datetime
    error_message: str | None = None
    error_reason: str | None = None
    completed_at: datetime | None = None
    metadata: dict | None = None
    picked_up_by_executor: bool = True
    # Simulates another worker finalizing the row between scan and update.
    race_status: str | None = None


class _FakeQuerySet:
    def __init__(self, rows: list[_FakeRow]):
        self._rows = list(rows)

    def filter(self, **kwargs):
        matched = []
        for row in self._rows:
            ok = True
            for key, value in kwargs.items():
                if key == "status__in":
                    current = (
                        row.race_status if row.race_status is not None else row.status
                    )
                    if current not in value:
                        ok = False
                elif key == "created_at__lte":
                    if row.created_at > value:
                        ok = False
                elif key == "updated_at__lte":
                    if row.updated_at > value:
                        ok = False
                elif key == "id":
                    if str(row.id) != str(value):
                        ok = False
                elif key == "picked_up_by_executor":
                    if row.picked_up_by_executor != value:
                        ok = False
                else:
                    if getattr(row, key) != value:
                        ok = False
                if not ok:
                    break
            if ok:
                matched.append(row)
        return _FakeQuerySet(matched)

    def order_by(self, *fields):
        rows = list(self._rows)
        for field_name in reversed(fields):
            reverse = field_name.startswith("-")
            attr = field_name.lstrip("-")
            rows.sort(key=lambda r: getattr(r, attr), reverse=reverse)
        return _FakeQuerySet(rows)

    def __getitem__(self, item):
        if isinstance(item, slice):
            return _FakeQuerySet(self._rows[item])
        return self._rows[item]

    def __iter__(self):
        return iter(self._rows)

    def update(self, **kwargs) -> int:
        updated = 0
        for row in self._rows:
            for key, value in kwargs.items():
                setattr(row, key, value)
            updated += 1
        return updated


class _FakeManager:
    def __init__(self, rows: list[_FakeRow]):
        self._rows = rows

    def filter(self, **kwargs):
        return _FakeQuerySet(self._rows).filter(**kwargs)


def _fake_prompt_opt_model(rows: list[_FakeRow]):
    class Status:
        PENDING = "pending"
        RUNNING = "running"
        COMPLETED = "completed"
        FAILED = "failed"

    return SimpleNamespace(
        Status=Status,
        no_workspace_objects=_FakeManager(rows),
    )


def _fake_agent_opt_model(rows: list[_FakeRow]):
    class OptimiserStatus:
        PENDING = "pending"
        RUNNING = "running"
        COMPLETED = "completed"
        FAILED = "failed"
        CANCELLED = "cancelled"

    return SimpleNamespace(
        OptimiserStatus=OptimiserStatus,
        no_workspace_objects=_FakeManager(rows),
    )


def _fake_test_exec_model(rows: list[_FakeRow]):
    class ExecutionStatus:
        PENDING = "pending"
        RUNNING = "running"
        EVALUATING = "evaluating"
        COMPLETED = "completed"
        FAILED = "failed"
        CANCELLED = "cancelled"
        CANCELLING = "cancelling"

    return SimpleNamespace(
        ExecutionStatus=ExecutionStatus,
        no_workspace_objects=_FakeManager(rows),
    )


class TestWorkerKillAndStrandedPromptOptimiserSweep:
    def test_worker_killed_mid_run_marks_prompt_optimiser_run_failed_with_reason(self):
        from simulate.services import stranded_runs_sweep as sweep

        # Run starts RUNNING while worker is live, then worker dies mid-run.
        run = _FakeRow(
            id="opt-run-1",
            status="running",
            created_at=NOW - timedelta(minutes=15),
            updated_at=NOW - timedelta(minutes=10),
        )
        worker_alive = {"opt-run-1": True}

        with (
            patch.object(
                sweep,
                "_prompt_optimiser_run_model",
                return_value=_fake_prompt_opt_model([run]),
            ),
            patch.object(
                sweep,
                "agent_prompt_optimiser_workflow_running",
                side_effect=lambda run_id: worker_alive.get(run_id, False),
            ),
        ):
            before_kill = sweep.sweep_stranded_prompt_optimiser_runs(now=NOW)
            assert before_kill == {"checked": 1, "failed": 0, "errors": 0}
            assert run.status == "running"
            assert run.error_message is None

            worker_alive["opt-run-1"] = False

            after_kill = sweep.sweep_stranded_prompt_optimiser_runs(now=NOW)
            assert after_kill == {"checked": 1, "failed": 1, "errors": 0}
            assert run.status == "failed"
            assert run.error_message == sweep.REASON_PROMPT_OPT_WORKER_LOST

    def test_db_loss_during_finalize_leaves_closed_workflow_and_sweep_marks_failed(
        self,
    ):
        from simulate.services import stranded_runs_sweep as sweep

        run = _FakeRow(
            id="opt-run-db-loss",
            status="running",
            created_at=NOW - timedelta(minutes=20),
            updated_at=NOW - timedelta(minutes=12),
        )
        with (
            patch.object(
                sweep,
                "_prompt_optimiser_run_model",
                return_value=_fake_prompt_opt_model([run]),
            ),
            patch.object(
                sweep,
                "agent_prompt_optimiser_workflow_running",
                return_value=False,
            ),
        ):
            counts = sweep.sweep_stranded_prompt_optimiser_runs(now=NOW)

        assert counts == {"checked": 1, "failed": 1, "errors": 0}
        assert run.status == "failed"
        assert run.error_message == sweep.REASON_PROMPT_OPT_WORKER_LOST

    def test_never_scheduled_pending_run_past_grace_gets_not_scheduled_reason(self):
        from simulate.services import stranded_runs_sweep as sweep

        pending = _FakeRow(
            id="opt-run-pending",
            status="pending",
            created_at=NOW - timedelta(minutes=10),
            updated_at=NOW - timedelta(minutes=10),
        )
        young = _FakeRow(
            id="opt-run-young",
            status="pending",
            created_at=NOW - timedelta(minutes=2),
            updated_at=NOW - timedelta(minutes=2),
        )
        with (
            patch.object(
                sweep,
                "_prompt_optimiser_run_model",
                return_value=_fake_prompt_opt_model([pending, young]),
            ),
            patch.object(
                sweep,
                "agent_prompt_optimiser_workflow_running",
                return_value=False,
            ) as check,
        ):
            counts = sweep.sweep_stranded_prompt_optimiser_runs(now=NOW)

        assert counts == {"checked": 1, "failed": 1, "errors": 0}
        assert pending.status == "failed"
        assert pending.error_message == sweep.REASON_PROMPT_OPT_NOT_SCHEDULED
        assert young.status == "pending"
        assert young.error_message is None
        check.assert_called_once_with("opt-run-pending")

    def test_long_run_stays_running_until_its_workflow_is_gone(self):
        from simulate.services import stranded_runs_sweep as sweep

        # The optimization step may be tried three times for up to 4 hours each.
        long_run = _FakeRow(
            id="opt-run-long",
            status="running",
            created_at=NOW - timedelta(hours=11),
            updated_at=NOW - timedelta(hours=6),
        )
        live = {"opt-run-long"}
        with (
            patch.object(
                sweep,
                "_prompt_optimiser_run_model",
                return_value=_fake_prompt_opt_model([long_run]),
            ),
            patch.object(
                sweep,
                "agent_prompt_optimiser_workflow_running",
                side_effect=lambda run_id: run_id in live,
            ),
        ):
            while_live = sweep.sweep_stranded_prompt_optimiser_runs(now=NOW)
            assert while_live == {"checked": 1, "failed": 0, "errors": 0}
            assert long_run.status == "running"
            assert long_run.error_message is None

            live.clear()
            after_loss = sweep.sweep_stranded_prompt_optimiser_runs(now=NOW)

        assert after_loss == {"checked": 1, "failed": 1, "errors": 0}
        assert long_run.status == "failed"
        assert long_run.error_message == sweep.REASON_PROMPT_OPT_WORKER_LOST

    def test_transient_temporal_error_leaves_run_active_and_sweeps_other_runs(self):
        from simulate.services import stranded_runs_sweep as sweep

        errored = _FakeRow(
            id="opt-run-err",
            status="running",
            created_at=NOW - timedelta(minutes=20),
            updated_at=NOW - timedelta(minutes=20),
        )
        lost = _FakeRow(
            id="opt-run-lost",
            status="running",
            created_at=NOW - timedelta(minutes=15),
            updated_at=NOW - timedelta(minutes=15),
        )

        def _check(run_id: str) -> bool:
            if run_id == "opt-run-err":
                raise RuntimeError("temporal unavailable")
            return False

        with (
            patch.object(
                sweep,
                "_prompt_optimiser_run_model",
                return_value=_fake_prompt_opt_model([errored, lost]),
            ),
            patch.object(
                sweep,
                "agent_prompt_optimiser_workflow_running",
                side_effect=_check,
            ),
        ):
            counts = sweep.sweep_stranded_prompt_optimiser_runs(now=NOW)

        assert counts == {"checked": 2, "failed": 1, "errors": 1}
        assert errored.status == "running"
        assert lost.status == "failed"
        assert lost.error_message == sweep.REASON_PROMPT_OPT_WORKER_LOST

    def test_already_terminal_run_is_not_overwritten_on_race(self):
        from simulate.services import stranded_runs_sweep as sweep

        raced = _FakeRow(
            id="opt-run-raced",
            status="running",
            created_at=NOW - timedelta(minutes=20),
            updated_at=NOW - timedelta(minutes=20),
        )
        model = _fake_prompt_opt_model([raced])

        def _workflow_gone_after_complete(_run_id: str) -> bool:
            raced.race_status = "completed"
            return False

        with (
            patch.object(sweep, "_prompt_optimiser_run_model", return_value=model),
            patch.object(
                sweep,
                "agent_prompt_optimiser_workflow_running",
                side_effect=_workflow_gone_after_complete,
            ),
        ):
            counts = sweep.sweep_stranded_prompt_optimiser_runs(now=NOW)

        assert counts == {"checked": 1, "failed": 0, "errors": 0}
        assert raced.error_message is None


class TestStrandedAgentOptimiserAndTestExecutionSweep:
    def test_stale_agent_optimiser_run_is_marked_failed_with_reason(self):
        from simulate.services import stranded_runs_sweep as sweep

        stale = _FakeRow(
            id="agent-opt-stale",
            status="running",
            created_at=NOW - timedelta(hours=2),
            updated_at=NOW - timedelta(hours=2),
            metadata={"existing": "keep"},
        )
        fresh = _FakeRow(
            id="agent-opt-fresh",
            status="running",
            created_at=NOW - timedelta(minutes=10),
            updated_at=NOW - timedelta(minutes=10),
            metadata={},
        )
        with patch.object(
            sweep,
            "_agent_optimiser_run_model",
            return_value=_fake_agent_opt_model([stale, fresh]),
        ):
            counts = sweep.sweep_stranded_agent_optimiser_runs(now=NOW)

        assert counts == {"checked": 1, "failed": 1, "errors": 0}
        assert stale.status == "failed"
        assert stale.metadata == {
            "existing": "keep",
            "error": sweep.REASON_AGENT_OPT_STALE,
        }
        assert fresh.status == "running"

    def test_worker_killed_mid_simulation_marks_test_execution_failed_with_reason(self):
        from simulate.services import stranded_runs_sweep as sweep

        stranded_exec = _FakeRow(
            id="exec-stranded",
            status="running",
            created_at=NOW - timedelta(minutes=15),
            updated_at=NOW - timedelta(minutes=10),
            picked_up_by_executor=True,
        )
        live_exec = _FakeRow(
            id="exec-live",
            status="running",
            created_at=NOW - timedelta(minutes=15),
            updated_at=NOW - timedelta(minutes=10),
            picked_up_by_executor=True,
        )
        chat_exec = _FakeRow(
            id="exec-chat",
            status="running",
            created_at=NOW - timedelta(minutes=15),
            updated_at=NOW - timedelta(minutes=10),
            picked_up_by_executor=False,
        )
        with (
            patch.object(
                sweep,
                "_test_execution_model",
                return_value=_fake_test_exec_model(
                    [stranded_exec, live_exec, chat_exec]
                ),
            ),
            patch.object(
                sweep,
                "test_execution_workflow_running",
                side_effect=lambda exec_id: exec_id == "exec-live",
            ),
        ):
            counts = sweep.sweep_stranded_test_executions(now=NOW)

        assert counts == {"checked": 2, "failed": 1, "errors": 0}
        assert stranded_exec.status == "failed"
        assert stranded_exec.error_reason == sweep.REASON_TEST_EXEC_WORKER_LOST
        assert stranded_exec.completed_at == NOW
        assert live_exec.status == "running"
        assert live_exec.error_reason is None
        assert chat_exec.status == "running"
        assert chat_exec.error_reason is None

    def test_sweep_stranded_runs_aggregates_and_isolates_categories(self):
        from simulate.services import stranded_runs_sweep as sweep

        with (
            patch.object(
                sweep,
                "sweep_stranded_prompt_optimiser_runs",
                return_value={"checked": 2, "failed": 1, "errors": 0},
            ),
            patch.object(
                sweep,
                "sweep_stranded_agent_optimiser_runs",
                side_effect=RuntimeError("db blip"),
            ),
            patch.object(
                sweep,
                "sweep_stranded_test_executions",
                return_value={"checked": 1, "failed": 1, "errors": 0},
            ),
        ):
            result = sweep.sweep_stranded_runs(now=NOW)

        assert result["prompt_optimiser"] == {"checked": 2, "failed": 1, "errors": 0}
        assert result["agent_optimiser"] == {"checked": 0, "failed": 0, "errors": 1}
        assert result["test_executions"] == {"checked": 1, "failed": 1, "errors": 0}


class TestTemporalWorkflowLivenessHelpers:
    def test_prompt_optimiser_liveness_distinguishes_running_terminated_not_found_and_outage(
        self, monkeypatch
    ):
        import sys
        from types import ModuleType

        handles = {}
        client = MagicMock()
        client.get_workflow_handle.side_effect = lambda wf_id: handles[wf_id]

        running_handle = MagicMock(
            describe=AsyncMock(
                return_value=SimpleNamespace(status=WorkflowExecutionStatus.RUNNING)
            )
        )
        terminated_handle = MagicMock(
            describe=AsyncMock(
                return_value=SimpleNamespace(status=WorkflowExecutionStatus.TERMINATED)
            )
        )
        missing_handle = MagicMock(
            describe=AsyncMock(
                side_effect=RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
            )
        )
        outage_handle = MagicMock(
            describe=AsyncMock(
                side_effect=RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")
            )
        )
        handles["agent-prompt-optimiser-r1"] = running_handle
        handles["agent-prompt-optimiser-r2"] = terminated_handle
        handles["agent-prompt-optimiser-r3"] = missing_handle
        handles["agent-prompt-optimiser-r4"] = outage_handle

        fake_client_mod = ModuleType("tfc.temporal.common.client")
        fake_client_mod.get_client = AsyncMock(return_value=client)
        monkeypatch.setitem(sys.modules, "tfc.temporal.common.client", fake_client_mod)

        fn = _ast_function(
            "tfc/temporal/agent_prompt_optimiser/client.py",
            "_agent_prompt_optimiser_workflow_running_async",
            {"_workflow_id": lambda run_id: f"agent-prompt-optimiser-{run_id}"},
        )
        assert asyncio.run(fn("r1")) is True
        assert asyncio.run(fn("r2")) is False
        assert asyncio.run(fn("r3")) is False
        with pytest.raises(RPCError):
            asyncio.run(fn("r4"))

    def test_test_execution_liveness_checks_both_native_and_hosted_runner_workflows(
        self, monkeypatch
    ):
        import sys
        from types import ModuleType

        handles = {}
        client = MagicMock()
        client.get_workflow_handle.side_effect = lambda wf_id: handles[wf_id]

        not_found = MagicMock(
            describe=AsyncMock(
                side_effect=RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
            )
        )
        running = MagicMock(
            describe=AsyncMock(
                return_value=SimpleNamespace(status=WorkflowExecutionStatus.RUNNING)
            )
        )
        terminated = MagicMock(
            describe=AsyncMock(
                return_value=SimpleNamespace(status=WorkflowExecutionStatus.TERMINATED)
            )
        )
        handles["test-exec-e1"] = not_found
        handles["sim-runner-e1"] = running
        handles["test-exec-e2"] = terminated
        handles["sim-runner-e2"] = not_found

        fake_client_mod = ModuleType("tfc.temporal.common.client")
        fake_client_mod.get_client = AsyncMock(return_value=client)
        monkeypatch.setitem(sys.modules, "tfc.temporal.common.client", fake_client_mod)

        fn = _ast_function(
            "simulate/temporal/client.py",
            "_test_execution_workflow_running_async",
            {
                "TEST_EXECUTION_WORKFLOW_ID_PREFIX": "test-exec",
                "SIMULATION_RUNNER_WORKFLOW_ID_PREFIX": "sim-runner",
            },
        )
        assert asyncio.run(fn("e1")) is True
        assert asyncio.run(fn("e2")) is False


class TestScheduleAndRegistryWiring:
    def test_stranded_simulate_runs_sweep_is_scheduled_and_registered(self):
        init_src = (ROOT / "tfc/temporal/schedules/__init__.py").read_text()
        assert "*SIMULATE_STRANDED_SCHEDULES" in init_src
        sim_sched_src = (
            ROOT / "tfc/temporal/schedules/simulate_stranded.py"
        ).read_text()
        sim_sched_tree = ast.parse(sim_sched_src)
        schedules = []
        for node in ast.walk(sim_sched_tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "ScheduleConfig"
            ):
                kwargs = {
                    kw.arg: ast.literal_eval(kw.value) for kw in node.keywords if kw.arg
                }
                schedules.append(kwargs)

        matches = [
            s
            for s in schedules
            if s.get("schedule_id") == "sweep-stranded-simulate-runs"
        ]
        assert len(matches) == 1
        schedule = matches[0]
        assert schedule["activity_name"] == "sweep_stranded_simulate_runs"
        assert schedule["queue"] == "default"
        assert schedule["interval_seconds"] == 300

        registry_tree = ast.parse(
            (ROOT / "tfc/temporal/common/registry.py").read_text()
        )
        modules = []
        for node in registry_tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Name)
                        and target.id == "TEMPORAL_ACTIVITY_MODULES"
                    ):
                        modules = ast.literal_eval(node.value)
        assert "simulate.tasks.stranded_runs_sweep" in modules


class TestLiveRunShapesPreservedBySweep:
    def test_live_native_rerun_within_12h_of_created_at_stays_running(self):
        from simulate.services import stranded_runs_sweep as sweep

        rerun_exec = _FakeRow(
            id="exec-native-rerun",
            status="running",
            created_at=NOW - timedelta(hours=2),
            updated_at=NOW - timedelta(minutes=15),
            picked_up_by_executor=True,
            metadata={"active_rerun_workflow_id": "rerun-coord-live-1"},
        )
        with (
            patch.object(
                sweep,
                "_test_execution_model",
                return_value=_fake_test_exec_model([rerun_exec]),
            ),
            patch.object(sweep, "test_execution_workflow_running", return_value=False),
            patch.object(
                sweep,
                "workflow_running_by_id",
                side_effect=lambda wf_id: wf_id == "rerun-coord-live-1",
            ),
        ):
            counts = sweep.sweep_stranded_test_executions(now=NOW)

        assert counts == {"checked": 1, "failed": 0, "errors": 0}
        assert rerun_exec.status == "running"
        assert rerun_exec.error_reason is None

    def test_live_rerun_of_day_old_execution_uses_latest_start_not_created_at(self):
        from simulate.services import stranded_runs_sweep as sweep

        day_old_rerun = _FakeRow(
            id="exec-day-old-rerun",
            status="running",
            created_at=NOW - timedelta(hours=26),
            updated_at=NOW - timedelta(minutes=20),
            picked_up_by_executor=True,
            metadata={"active_rerun_workflow_id": "rerun-coord-live-2"},
        )
        with (
            patch.object(
                sweep,
                "_test_execution_model",
                return_value=_fake_test_exec_model([day_old_rerun]),
            ),
            patch.object(sweep, "test_execution_workflow_running", return_value=False),
            patch.object(
                sweep,
                "workflow_running_by_id",
                side_effect=lambda wf_id: wf_id == "rerun-coord-live-2",
            ),
        ):
            counts = sweep.sweep_stranded_test_executions(now=NOW)

        assert counts == {"checked": 1, "failed": 0, "errors": 0}
        assert day_old_rerun.status == "running"
        assert day_old_rerun.error_reason is None

    @pytest.mark.parametrize(
        ("metadata", "live_workflow_id"),
        [
            ({}, "test-exec-exec-long"),
            ({"active_rerun_workflow_id": "rerun-coord-long"}, "rerun-coord-long"),
            (
                {"harness_job_id": "hh-job-7", "result_sink": "hosted_harness"},
                "hosted-harness-hh-job-7",
            ),
        ],
        ids=["native", "rerun", "hosted"],
    )
    def test_long_run_stays_running_until_its_workflow_is_gone(
        self, metadata, live_workflow_id
    ):
        from simulate.services import stranded_runs_sweep as sweep

        long_run = _FakeRow(
            id="exec-long",
            status="running",
            created_at=NOW - timedelta(hours=50),
            updated_at=NOW - timedelta(hours=30),
            picked_up_by_executor=True,
            metadata=metadata,
        )
        live = {live_workflow_id}
        with (
            patch.object(
                sweep,
                "_test_execution_model",
                return_value=_fake_test_exec_model([long_run]),
            ),
            patch.object(
                sweep,
                "test_execution_workflow_running",
                side_effect=lambda exec_id: f"test-exec-{exec_id}" in live,
            ),
            patch.object(
                sweep,
                "workflow_running_by_id",
                side_effect=lambda wf_id: wf_id in live,
            ),
        ):
            while_live = sweep.sweep_stranded_test_executions(now=NOW)
            assert while_live == {"checked": 1, "failed": 0, "errors": 0}
            assert long_run.status == "running"
            assert long_run.error_reason is None

            live.clear()
            after_loss = sweep.sweep_stranded_test_executions(now=NOW)

        assert after_loss == {"checked": 1, "failed": 1, "errors": 0}
        assert long_run.status == "failed"
        assert long_run.error_reason == sweep.REASON_TEST_EXEC_WORKER_LOST

    def test_live_hosted_harness_execution_with_gateway_workflow_stays_pending(self):
        from simulate.services import stranded_runs_sweep as sweep

        hosted_exec = _FakeRow(
            id="exec-hosted-harness",
            status="pending",
            created_at=NOW - timedelta(minutes=10),
            updated_at=NOW - timedelta(minutes=10),
            picked_up_by_executor=True,
            metadata={
                "harness_job_id": "hh-job-42",
                "result_sink": "hosted_harness",
            },
        )
        with (
            patch.object(
                sweep,
                "_test_execution_model",
                return_value=_fake_test_exec_model([hosted_exec]),
            ),
            patch.object(sweep, "test_execution_workflow_running", return_value=False),
            patch.object(
                sweep,
                "workflow_running_by_id",
                side_effect=lambda wf_id: wf_id == "hosted-harness-hh-job-42",
            ),
        ):
            counts = sweep.sweep_stranded_test_executions(now=NOW)

        assert counts == {"checked": 1, "failed": 0, "errors": 0}
        assert hosted_exec.status == "pending"
        assert hosted_exec.error_reason is None

    def test_sdk_owned_execution_without_temporal_workflow_stays_pending(self):
        from simulate.services import stranded_runs_sweep as sweep

        sdk_exec = _FakeRow(
            id="exec-sdk-owned",
            status="pending",
            created_at=NOW - timedelta(minutes=10),
            updated_at=NOW - timedelta(minutes=10),
            picked_up_by_executor=True,
            metadata={"result_sink": "sdk"},
        )
        with (
            patch.object(
                sweep,
                "_test_execution_model",
                return_value=_fake_test_exec_model([sdk_exec]),
            ),
            patch.object(sweep, "test_execution_workflow_running", return_value=False),
            patch.object(sweep, "workflow_running_by_id", return_value=False),
        ):
            counts = sweep.sweep_stranded_test_executions(now=NOW)

        assert counts == {"checked": 1, "failed": 0, "errors": 0}
        assert sdk_exec.status == "pending"
        assert sdk_exec.error_reason is None


@pytest.mark.django_db
class TestStrandedRunsSweepLiveDbShapes:
    def test_sweep_stranded_runs_preserves_all_live_execution_shapes(
        self, organization, workspace
    ):
        from django.utils import timezone as dj_tz

        from simulate.models.hosted_harness import HostedHarnessJob
        from simulate.models.run_test import RunTest
        from simulate.models.test_execution import TestExecution
        from simulate.services import stranded_runs_sweep as sweep

        now = dj_tz.now()
        run_test = RunTest.objects.create(
            name="Stranded Live Shapes DB Test",
            organization=organization,
            workspace=workspace,
        )

        # 1. Native live execution driven by test-exec-<id>
        native_live = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.RUNNING,
            picked_up_by_executor=True,
        )
        TestExecution.no_workspace_objects.filter(id=native_live.id).update(
            created_at=now - timedelta(minutes=20),
            started_at=now - timedelta(minutes=20),
            updated_at=now - timedelta(minutes=20),
        )

        # 2. Native rerun 2h after created_at with active_rerun_workflow_id running
        native_rerun = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.RUNNING,
            picked_up_by_executor=True,
            execution_metadata={"active_rerun_workflow_id": "rerun-live-2h"},
        )
        TestExecution.no_workspace_objects.filter(id=native_rerun.id).update(
            created_at=now - timedelta(hours=2),
            started_at=now - timedelta(hours=2),
            updated_at=now - timedelta(minutes=10),
        )

        # 3. Rerun of a day-old execution whose rerun started 10m ago
        day_old_rerun = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.RUNNING,
            picked_up_by_executor=True,
            execution_metadata={"active_rerun_workflow_id": "rerun-live-day-old"},
        )
        TestExecution.no_workspace_objects.filter(id=day_old_rerun.id).update(
            created_at=now - timedelta(hours=26),
            started_at=now - timedelta(hours=26),
            updated_at=now - timedelta(minutes=10),
        )

        # 4. Hosted-harness execution driven by hosted-harness-<job>
        hosted_exec = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.PENDING,
            picked_up_by_executor=True,
        )
        hosted_job = HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_test=run_test,
            test_execution=hosted_exec,
            run_id=uuid.uuid4(),
            idempotency_key=f"hh-{uuid.uuid4().hex}",
            request_digest=f"sha256:{'0' * 64}",
            schema_version="v1",
            seed=1,
            scenario_count=1,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=now + timedelta(hours=1),
            payload={},
        )
        TestExecution.no_workspace_objects.filter(id=hosted_exec.id).update(
            created_at=now - timedelta(minutes=10),
            started_at=now - timedelta(minutes=10),
            updated_at=now - timedelta(minutes=10),
            execution_metadata={
                "harness_job_id": str(hosted_job.id),
                "result_sink": "hosted_harness",
            },
        )

        # 5. Pre-allocation ALK SDK execution (legacy shape with no RESULT_SINK_KEY)
        sdk_exec = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.PENDING,
            picked_up_by_executor=True,
            total_calls=0,
            execution_metadata={},
        )
        TestExecution.no_workspace_objects.filter(id=sdk_exec.id).update(
            created_at=now - timedelta(minutes=10),
            started_at=now - timedelta(minutes=10),
            updated_at=now - timedelta(minutes=10),
        )

        # 6. Genuine stranded execution (must still be swept)
        stranded_exec = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.RUNNING,
            picked_up_by_executor=True,
            execution_metadata={},
        )
        TestExecution.no_workspace_objects.filter(id=stranded_exec.id).update(
            created_at=now - timedelta(minutes=15),
            started_at=now - timedelta(minutes=15),
            updated_at=now - timedelta(minutes=15),
        )

        live_workflows = {
            "rerun-live-2h",
            "rerun-live-day-old",
            f"hosted-harness-{hosted_job.id}",
        }
        with (
            patch.object(
                sweep,
                "test_execution_workflow_running",
                side_effect=lambda eid: str(eid) == str(native_live.id),
            ),
            patch.object(
                sweep,
                "workflow_running_by_id",
                side_effect=lambda wf_id: wf_id in live_workflows,
            ),
        ):
            result = sweep.sweep_stranded_runs(now=now)

        assert result["test_executions"]["errors"] == 0
        for row, expected in (
            (native_live, TestExecution.ExecutionStatus.RUNNING),
            (native_rerun, TestExecution.ExecutionStatus.RUNNING),
            (day_old_rerun, TestExecution.ExecutionStatus.RUNNING),
            (hosted_exec, TestExecution.ExecutionStatus.PENDING),
            (sdk_exec, TestExecution.ExecutionStatus.PENDING),
            (stranded_exec, TestExecution.ExecutionStatus.FAILED),
        ):
            row.refresh_from_db()
            assert row.status == expected, (
                f"{row.id} expected {expected}, got {row.status}"
            )
