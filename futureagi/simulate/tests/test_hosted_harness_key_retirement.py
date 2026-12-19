"""Tests that every hosted harness job ending retires recorded sandbox keys and retries failed revokes."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

_SIMULATE_DIR = Path(__file__).resolve().parents[1]
_SERVICES_DIR = _SIMULATE_DIR / "services"
_TASKS_DIR = _SIMULATE_DIR / "tasks"
_REGISTRY_PATH = (
    Path(__file__).resolve().parents[2] / "tfc" / "temporal" / "common" / "registry.py"
)


def _function_calls(path: Path, func_name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            called: set[str] = set()
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    if isinstance(child.func, ast.Name):
                        called.add(child.func.id)
                    elif isinstance(child.func, ast.Attribute):
                        called.add(child.func.attr)
            return called
    raise AssertionError(f"Function {func_name!r} not found in {path}")


class TestEveryHostedJobEndingRetiresSandboxKeys:
    """Every terminal hosted job ending must schedule sandbox key retirement."""

    @pytest.mark.parametrize(
        ("rel_path", "func_name"),
        [
            ("services/hosted_harness.py", "_settle_job"),
            ("services/hosted_harness.py", "request_cancellation"),
            ("services/hosted_harness.py", "_close_unstarted"),
            ("services/hosted_harness.py", "_launch_hosted_rerun_workflow"),
            ("services/hosted_harness.py", "fail_unscheduled"),
            ("services/hosted_harness_gateway.py", "_cancel"),
            ("temporal/activities/hosted_harness_gateway.py", "_fail"),
            ("services/public_benchmark_runtime/e2b_jobs.py", "record_benchmark_job"),
            ("services/harness_source_reviews.py", "_end_design_reviewed_owner"),
            ("services/harness_releases.py", "_settle_adaptation"),
            ("services/harness_releases.py", "_settle_customization"),
            ("services/harness_build_questions.py", "expire_parked_builds"),
            ("services/harness_designs.py", "complete_design"),
            ("services/harness_design_review.py", "_close_reading"),
            ("services/harness_build_checkpoint.py", "_fail_locked_for_rounds"),
            ("services/harness_held_builds.py", "_fail"),
            ("services/harness_reviewed_builds.py", "complete"),
        ],
    )
    def test_ending_schedules_sandbox_key_retirement(
        self, rel_path: str, func_name: str
    ) -> None:
        calls = _function_calls(_SIMULATE_DIR / rel_path, func_name)
        assert "schedule_job_sandbox_key_retirement" in calls, (
            f"{rel_path}:{func_name} ends a hosted job without calling "
            "schedule_job_sandbox_key_retirement"
        )

    def test_benchmark_ending_retires_before_early_return(self) -> None:
        source = (_SERVICES_DIR / "hosted_harness.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        settle_fn = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_settle_job"
        )
        retire_lines = [
            child.lineno
            for child in ast.walk(settle_fn)
            if isinstance(child, ast.Call)
            and (
                (
                    isinstance(child.func, ast.Name)
                    and child.func.id == "schedule_job_sandbox_key_retirement"
                )
                or (
                    isinstance(child.func, ast.Attribute)
                    and child.func.attr == "schedule_job_sandbox_key_retirement"
                )
            )
        ]
        benchmark_if_lines = [
            child.lineno
            for child in ast.walk(settle_fn)
            if isinstance(child, ast.Constant) and child.value == "benchmark_job"
        ]
        assert retire_lines, (
            "schedule_job_sandbox_key_retirement not called in _settle_job"
        )
        # The benchmark_job early-return branch starts at the second "benchmark_job" check.
        assert min(retire_lines) < max(benchmark_if_lines), (
            "schedule_job_sandbox_key_retirement must run before the benchmark_job early return"
        )

    def test_retry_activity_registered_in_temporal_registry(self) -> None:
        registry_text = _REGISTRY_PATH.read_text(encoding="utf-8")
        assert '"simulate.tasks.hosted_harness_key_retirement"' in registry_text


class TestSandboxKeyRetirementAndRetryBehavior:
    """Behavioral tests for retiring recorded job keys and retrying failed revokes."""

    def _load_retirement_module(self):
        path = _SERVICES_DIR / "hosted_harness_key_retirement.py"
        assert path.is_file(), "hosted_harness_key_retirement.py does not exist"
        spec = importlib.util.spec_from_file_location(
            "simulate.services.hosted_harness_key_retirement", path
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _load_task_module(self):
        path = _TASKS_DIR / "hosted_harness_key_retirement.py"
        assert path.is_file(), "tasks/hosted_harness_key_retirement.py does not exist"
        spec = importlib.util.spec_from_file_location(
            "simulate.tasks.hosted_harness_key_retirement", path
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_retires_both_job_and_author_recorded_keys(self) -> None:
        mod = self._load_retirement_module()
        recorded = {"job-42": "key-exec-1", "author-42": "key-auth-2"}
        revoked_calls: list[tuple[str, str | None]] = []

        def fake_peek(run_id: str) -> str | None:
            return recorded.get(run_id)

        def fake_revoke(run_id: str, *, key_id: str | None = None) -> bool:
            revoked_calls.append((run_id, key_id))
            return True

        fake_ephemeral = SimpleNamespace(
            _peek_key_id=fake_peek,
            revoke_ephemeral_sandbox_key=fake_revoke,
        )
        fake_tasks = SimpleNamespace(
            schedule_sandbox_key_revoke_retry=MagicMock(return_value=True)
        )
        with patch.dict(
            "sys.modules",
            {
                "simulate.services.sandbox_ephemeral_key": fake_ephemeral,
                "simulate.tasks.hosted_harness_key_retirement": fake_tasks,
            },
        ):
            failed = mod.retire_job_sandbox_keys("42")

        assert failed == []
        assert revoked_calls == [("job-42", "key-exec-1"), ("author-42", "key-auth-2")]
        fake_tasks.schedule_sandbox_key_revoke_retry.assert_not_called()

    def test_failed_revoke_is_scheduled_for_retry_not_dropped(self) -> None:
        mod = self._load_retirement_module()
        recorded = {"job-99": "key-exec-99", "author-99": "key-auth-99"}

        def fake_peek(run_id: str) -> str | None:
            return recorded.get(run_id)

        def fake_revoke(run_id: str, *, key_id: str | None = None) -> bool:
            # Execution key fails transiently; authoring key succeeds.
            return run_id != "job-99"

        fake_ephemeral = SimpleNamespace(
            _peek_key_id=fake_peek,
            revoke_ephemeral_sandbox_key=fake_revoke,
        )
        retry_mock = MagicMock(return_value=True)
        fake_tasks = SimpleNamespace(schedule_sandbox_key_revoke_retry=retry_mock)
        with patch.dict(
            "sys.modules",
            {
                "simulate.services.sandbox_ephemeral_key": fake_ephemeral,
                "simulate.tasks.hosted_harness_key_retirement": fake_tasks,
            },
        ):
            failed = mod.retire_job_sandbox_keys("99")

        assert failed == ["job-99"]
        retry_mock.assert_called_once_with("99", "job-99", "key-exec-99")

    def test_no_recorded_keys_is_a_noop(self) -> None:
        mod = self._load_retirement_module()
        revoke_mock = MagicMock(return_value=True)
        retry_mock = MagicMock(return_value=True)
        fake_ephemeral = SimpleNamespace(
            _peek_key_id=lambda _run_id: None,
            revoke_ephemeral_sandbox_key=revoke_mock,
        )
        fake_tasks = SimpleNamespace(schedule_sandbox_key_revoke_retry=retry_mock)
        with patch.dict(
            "sys.modules",
            {
                "simulate.services.sandbox_ephemeral_key": fake_ephemeral,
                "simulate.tasks.hosted_harness_key_retirement": fake_tasks,
            },
        ):
            failed = mod.retire_job_sandbox_keys("empty-job")

        assert failed == []
        revoke_mock.assert_not_called()
        retry_mock.assert_not_called()

    def test_retry_activity_raises_on_failed_revoke_and_succeeds_on_confirm(
        self,
    ) -> None:
        fake_temporal_drop_in = SimpleNamespace(
            temporal_activity=lambda **_kw: lambda fn: fn
        )
        fake_temporalio_common = SimpleNamespace(
            WorkflowIDConflictPolicy=SimpleNamespace(USE_EXISTING="USE_EXISTING")
        )
        fake_structlog = SimpleNamespace(get_logger=lambda _name: MagicMock())
        with patch.dict(
            "sys.modules",
            {
                "structlog": fake_structlog,
                "temporalio": SimpleNamespace(common=fake_temporalio_common),
                "temporalio.common": fake_temporalio_common,
                "tfc": SimpleNamespace(),
                "tfc.temporal": SimpleNamespace(),
                "tfc.temporal.drop_in": fake_temporal_drop_in,
            },
        ):
            task_mod = self._load_task_module()

            fake_ephemeral_fail = SimpleNamespace(
                revoke_ephemeral_sandbox_key=MagicMock(return_value=False)
            )
            with patch.dict(
                "sys.modules",
                {"simulate.services.sandbox_ephemeral_key": fake_ephemeral_fail},
            ):
                with pytest.raises(task_mod.SandboxKeyRevokeFailed):
                    task_mod.retry_hosted_harness_sandbox_key_revoke(
                        "99", "job-99", "key-exec-99"
                    )

            fake_ephemeral_ok = SimpleNamespace(
                revoke_ephemeral_sandbox_key=MagicMock(return_value=True)
            )
            with patch.dict(
                "sys.modules",
                {"simulate.services.sandbox_ephemeral_key": fake_ephemeral_ok},
            ):
                result = task_mod.retry_hosted_harness_sandbox_key_revoke(
                    "99", "job-99", "key-exec-99"
                )
            assert result == {
                "job_id": "99",
                "run_id": "job-99",
                "key_id": "key-exec-99",
                "revoked": True,
            }

    def test_exception_during_revoke_is_scheduled_for_retry_not_dropped(self) -> None:
        mod = self._load_retirement_module()
        recorded = {"job-77": "key-exec-77"}

        def fake_peek(run_id: str) -> str | None:
            return recorded.get(run_id)

        def failing_revoke(run_id: str, *, key_id: str | None = None) -> bool:
            raise RuntimeError("gateway connection reset")

        fake_ephemeral = SimpleNamespace(
            _peek_key_id=fake_peek,
            revoke_ephemeral_sandbox_key=failing_revoke,
        )
        retry_mock = MagicMock(return_value=True)
        fake_tasks = SimpleNamespace(schedule_sandbox_key_revoke_retry=retry_mock)
        with patch.dict(
            "sys.modules",
            {
                "simulate.services.sandbox_ephemeral_key": fake_ephemeral,
                "simulate.tasks.hosted_harness_key_retirement": fake_tasks,
            },
        ):
            failed = mod.retire_job_sandbox_keys("77")

        assert failed == ["job-77"]
        retry_mock.assert_called_once_with("77", "job-77", "key-exec-77")

    def test_schedule_job_sandbox_key_retirement_uses_on_commit_robust(self) -> None:
        import sys

        mod = self._load_retirement_module()
        callbacks: list[tuple[object, bool]] = []

        def fake_on_commit(fn, *, robust: bool = False) -> None:
            callbacks.append((fn, robust))

        if "django.db" in sys.modules:
            db_ctx = patch(
                "django.db.transaction.on_commit", side_effect=fake_on_commit
            )
        else:
            fake_django_db = SimpleNamespace(
                transaction=SimpleNamespace(on_commit=fake_on_commit)
            )
            db_ctx = patch.dict(
                "sys.modules",
                {
                    "django": SimpleNamespace(db=fake_django_db),
                    "django.db": fake_django_db,
                },
            )
        with (
            db_ctx,
            patch.object(
                mod, "retire_job_sandbox_keys", return_value=[]
            ) as retire_mock,
        ):
            mod.schedule_job_sandbox_key_retirement("job-uuid-123")
            assert len(callbacks) == 1
            cb, robust = callbacks[0]
            assert robust is True
            retire_mock.assert_not_called()
            cb()
            retire_mock.assert_called_once_with("job-uuid-123")

    def test_schedule_job_sandbox_key_retirement_supports_one_arg_on_commit_stub(
        self,
    ) -> None:
        import sys

        mod = self._load_retirement_module()
        callbacks: list[object] = []

        def one_arg_on_commit(fn) -> None:
            callbacks.append(fn)

        if "django.db" in sys.modules:
            db_ctx = patch(
                "django.db.transaction.on_commit", side_effect=one_arg_on_commit
            )
        else:
            fake_django_db = SimpleNamespace(
                transaction=SimpleNamespace(on_commit=one_arg_on_commit)
            )
            db_ctx = patch.dict(
                "sys.modules",
                {
                    "django": SimpleNamespace(db=fake_django_db),
                    "django.db": fake_django_db,
                },
            )
        with (
            db_ctx,
            patch.object(
                mod, "retire_job_sandbox_keys", return_value=[]
            ) as retire_mock,
        ):
            mod.schedule_job_sandbox_key_retirement("job-uuid-456")
            assert len(callbacks) == 1
            retire_mock.assert_not_called()
            callbacks[0]()
            retire_mock.assert_called_once_with("job-uuid-456")
