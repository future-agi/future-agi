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


class TestFallbackReadingModelTokenRetirement:
    """Regression tests proving fallback reading-model tokens are retired at hosted job end."""

    @staticmethod
    def _mint_and_remember(
        run_id: str,
        *,
        organization_id: str = "7d1f6c1e-0000-4000-8000-000000000101",
    ) -> str:
        from simulate.services import reading_model_credentials

        token, _expires_at = reading_model_credentials.mint(
            organization_id=organization_id,
            models=("vertex_ai/gemini-3.7-flash",),
            run_seconds=600,
            label=run_id,
        )
        reading_model_credentials.remember_run_token(run_id, token, 600)
        return token

    def test_retires_job_and_author_fallback_tokens_without_affecting_active_runs(
        self,
    ) -> None:
        from simulate.services import reading_model_credentials
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_key_retirement import (
            retire_job_sandbox_keys,
        )

        job_id = "retire-fallback-01"
        active_job_id = "active-fallback-02"
        chat_conv_id = "active-chat-03"

        job_token = self._mint_and_remember(f"job-{job_id}")
        author_token = self._mint_and_remember(f"author-{job_id}")
        active_job_token = self._mint_and_remember(f"job-{active_job_id}")
        chat_token = self._mint_and_remember(f"chat-{chat_conv_id}")

        try:
            assert (
                reading_model_credentials.authorize(job_token).label == f"job-{job_id}"
            )
            assert (
                reading_model_credentials.authorize(author_token).label
                == f"author-{job_id}"
            )

            failed = retire_job_sandbox_keys(job_id)

            assert failed == []
            for revoked_token, run_id in (
                (job_token, f"job-{job_id}"),
                (author_token, f"author-{job_id}"),
            ):
                with pytest.raises(HostedHarnessError) as exc_info:
                    reading_model_credentials.authorize(revoked_token)
                assert exc_info.value.status_code == 401
                assert reading_model_credentials._peek_run_token(run_id) is None

            # Active sibling jobs and chat conversations keep their live tokens.
            assert (
                reading_model_credentials.authorize(active_job_token).label
                == f"job-{active_job_id}"
            )
            assert (
                reading_model_credentials.authorize(chat_token).label
                == f"chat-{chat_conv_id}"
            )
        finally:
            reading_model_credentials.revoke_run_token(f"job-{active_job_id}")
            reading_model_credentials.revoke_run_token(f"chat-{chat_conv_id}")

    def test_repeated_retirement_and_already_revoked_or_missing_tokens_are_idempotent(
        self,
    ) -> None:
        from simulate.services import reading_model_credentials
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_key_retirement import (
            retire_job_sandbox_keys,
        )

        # Missing token is a clean no-op.
        assert retire_job_sandbox_keys("never-minted-job") == []

        # Repeated retirement after a token was minted is idempotent.
        job_id = "repeat-retire-01"
        token = self._mint_and_remember(f"job-{job_id}")
        assert retire_job_sandbox_keys(job_id) == []
        with pytest.raises(HostedHarnessError) as exc_info:
            reading_model_credentials.authorize(token)
        assert exc_info.value.status_code == 401
        assert retire_job_sandbox_keys(job_id) == []

        # Already-revoked token whose run mapping still lingers is cleaned up safely.
        already_id = "already-revoked-02"
        already_token = self._mint_and_remember(f"job-{already_id}")
        reading_model_credentials.revoke(already_token)
        assert (
            reading_model_credentials._peek_run_token(f"job-{already_id}")
            == already_token
        )
        assert retire_job_sandbox_keys(already_id) == []
        assert reading_model_credentials._peek_run_token(f"job-{already_id}") is None

    def test_retires_cross_worker_cached_token_and_stale_in_memory_token(self) -> None:
        from simulate.services import reading_model_credentials
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_key_retirement import (
            retire_job_sandbox_keys,
        )

        # Cross-worker: remembered in shared cache, absent from this worker's in-memory map.
        cross_id = "cross-worker-01"
        cross_token = self._mint_and_remember(f"job-{cross_id}")
        with reading_model_credentials._ACTIVE_RUN_TOKENS_LOCK:
            reading_model_credentials._ACTIVE_RUN_TOKENS.pop(f"job-{cross_id}", None)

        assert retire_job_sandbox_keys(cross_id) == []
        with pytest.raises(HostedHarnessError) as exc_info:
            reading_model_credentials.authorize(cross_token)
        assert exc_info.value.status_code == 401
        assert reading_model_credentials._peek_run_token(f"job-{cross_id}") is None

        # Stale local in-memory token alongside a newer token in shared cache.
        stale_id = "stale-local-02"
        stale_token = self._mint_and_remember(f"job-{stale_id}")
        newer_token = self._mint_and_remember(f"job-{stale_id}")
        with reading_model_credentials._ACTIVE_RUN_TOKENS_LOCK:
            reading_model_credentials._ACTIVE_RUN_TOKENS[f"job-{stale_id}"] = (
                stale_token
            )

        assert retire_job_sandbox_keys(stale_id) == []
        for token in (stale_token, newer_token):
            with pytest.raises(HostedHarnessError) as exc_info:
                reading_model_credentials.authorize(token)
            assert exc_info.value.status_code == 401
        assert reading_model_credentials._peek_run_token(f"job-{stale_id}") is None

    def test_ephemeral_key_and_reading_token_retirement_isolate_each_other_errors(
        self,
    ) -> None:
        from simulate.services import reading_model_credentials
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_key_retirement import (
            retire_job_sandbox_keys,
        )

        # Ephemeral revoke failure still retires the fallback reading-model token.
        job_id = "isolated-error-01"
        token = self._mint_and_remember(f"job-{job_id}")
        fake_ephemeral = SimpleNamespace(
            _peek_key_id=lambda run_id: (
                "key-fail-1" if run_id == f"job-{job_id}" else None
            ),
            revoke_ephemeral_sandbox_key=MagicMock(
                side_effect=RuntimeError("gateway down")
            ),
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
            failed = retire_job_sandbox_keys(job_id)

        assert failed == [f"job-{job_id}"]
        fake_tasks.schedule_sandbox_key_revoke_retry.assert_called_once_with(
            job_id, f"job-{job_id}", "key-fail-1"
        )
        with pytest.raises(HostedHarnessError) as exc_info:
            reading_model_credentials.authorize(token)
        assert exc_info.value.status_code == 401

        # Reading-model peek/revoke error does not raise or block ephemeral key revoke.
        job_id_2 = "isolated-error-02"
        revoke_ephemeral = MagicMock(return_value=True)
        fake_ephemeral_ok = SimpleNamespace(
            _peek_key_id=lambda run_id: (
                "key-ok-2" if run_id == f"job-{job_id_2}" else None
            ),
            revoke_ephemeral_sandbox_key=revoke_ephemeral,
        )
        with (
            patch.dict(
                "sys.modules",
                {
                    "simulate.services.sandbox_ephemeral_key": fake_ephemeral_ok,
                    "simulate.tasks.hosted_harness_key_retirement": fake_tasks,
                },
            ),
            patch.object(
                reading_model_credentials,
                "_peek_run_token",
                side_effect=RuntimeError("cache unreachable"),
            ),
        ):
            failed_2 = retire_job_sandbox_keys(job_id_2)

        assert failed_2 == []
        revoke_ephemeral.assert_called_once_with(f"job-{job_id_2}", key_id="key-ok-2")

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
    def test_hosted_job_end_revokes_fallback_reading_model_tokens_in_postgres_and_redis(
        self,
        organization,
        outcome: str,
    ) -> None:
        import os
        import uuid

        from django.core.cache import cache
        from django.test import override_settings

        from simulate.models import HostedHarnessJob
        from simulate.services import reading_model_credentials
        from simulate.services.hosted_harness import (
            HostedHarnessError,
            create_hosted_job,
            fail_unscheduled,
            record_cleanup,
            register_attempt,
            request_cancellation,
        )
        from simulate.services.hosted_harness_key_retirement import (
            retire_job_sandbox_keys,
        )
        from simulate.tests.hosted_job_payloads import hosted_job_payload

        redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
        redis_caches = {
            "default": {
                "BACKEND": "django_redis.cache.RedisCache",
                "LOCATION": redis_url,
                "KEY_PREFIX": f"retire-rd-{uuid.uuid4().hex[:8]}",
                "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
            }
        }

        with override_settings(CACHES=redis_caches):
            try:
                payload = hosted_job_payload()
                payload["metadata"] = {"design": True}
                job, _ = create_hosted_job(
                    organization,
                    payload,
                    idempotency_key=f"retire-fallback-{outcome}-{uuid.uuid4().hex[:8]}",
                )
                active_job, _ = create_hosted_job(
                    organization,
                    payload,
                    idempotency_key=f"active-fallback-{outcome}-{uuid.uuid4().hex[:8]}",
                )

                job_token = self._mint_and_remember(
                    f"job-{job.id}", organization_id=str(organization.id)
                )
                author_token = self._mint_and_remember(
                    f"author-{job.id}", organization_id=str(organization.id)
                )
                active_token = self._mint_and_remember(
                    f"job-{active_job.id}", organization_id=str(organization.id)
                )

                # Clear local in-memory state so retirement must resolve tokens via Redis.
                with reading_model_credentials._ACTIVE_RUN_TOKENS_LOCK:
                    reading_model_credentials._ACTIVE_RUN_TOKENS.pop(
                        f"job-{job.id}", None
                    )
                    reading_model_credentials._ACTIVE_RUN_TOKENS.pop(
                        f"author-{job.id}", None
                    )

                assert reading_model_credentials.authorize(
                    job_token
                ).organization_id == str(organization.id)
                assert reading_model_credentials.authorize(
                    author_token
                ).organization_id == str(organization.id)

                if outcome == "success":
                    attempt = register_attempt(
                        job.id,
                        endpoint_base_url="https://platform.example.test",
                        provider_ref="sbx-done",
                    ).attempt
                    attempt.terminal_stage = "completed"
                    attempt.save(update_fields=["terminal_stage", "updated_at"])
                    settled = record_cleanup(
                        attempt.id,
                        provider_ref=attempt.provider_ref or "sbx-done",
                        verified_absent=True,
                    )
                    assert settled.state == HostedHarnessJob.State.COMPLETED
                elif outcome == "failure":
                    ended_at = fail_unscheduled(job, "scheduler unavailable")
                    assert ended_at is not None
                    job.refresh_from_db()
                    assert job.state == HostedHarnessJob.State.FAILED
                else:
                    attempt = register_attempt(
                        job.id,
                        endpoint_base_url="https://platform.example.test",
                        provider_ref="sbx-cancel",
                    ).attempt
                    canceling = request_cancellation(job, reason="user_canceled")
                    assert canceling.state == HostedHarnessJob.State.CLEANING_UP
                    canceled = record_cleanup(
                        attempt.id,
                        provider_ref=attempt.provider_ref or "sbx-cancel",
                        verified_absent=True,
                    )
                    assert canceled.state == HostedHarnessJob.State.CANCELED

                # Both execution and authoring fallback tokens must be revoked in Redis on commit.
                for revoked_token, run_id in (
                    (job_token, f"job-{job.id}"),
                    (author_token, f"author-{job.id}"),
                ):
                    with pytest.raises(HostedHarnessError) as exc_info:
                        reading_model_credentials.authorize(revoked_token)
                    assert exc_info.value.status_code == 401
                    assert reading_model_credentials._peek_run_token(run_id) is None

                # Concurrent active job token stays valid in Redis.
                assert reading_model_credentials.authorize(
                    active_token
                ).organization_id == str(organization.id)

                # Repeated retirement is an idempotent no-op.
                assert retire_job_sandbox_keys(job.id) == []
            finally:
                reading_model_credentials.revoke_run_token(f"job-{active_job.id}")
                cache.delete_pattern("*")
