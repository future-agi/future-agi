"""Lifecycle unit tests for resumable environment build checkpoints, diagnosis,
redaction, cancellation/stop ordering, fallback events, and cleanup."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import tarfile
import uuid
from contextlib import ExitStack, nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from minio.error import S3Error

from simulate.constants.hosted_harness import USER_CANCELED
from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessEvent,
    HostedHarnessJob,
)
from simulate.services import harness_build_checkpoint as cp
from simulate.services.harness_build_diagnosis import diagnose_build_failure
from simulate.services.hosted_harness import (
    DELETE_CANCEL_REASON,
    _close_unstarted,
    _settle_job,
    _soft_delete,
    finish_deferred_delete,
    record_cleanup,
)
from simulate.services.hosted_harness_diagnostics import (
    cache_attempt_redaction_values,
    forget_attempt_redaction_values,
    redact_log_text,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.hosted_sandbox.base import (
    SandboxFileNotFoundError,
    SandboxNotFoundError,
    SandboxProviderError,
)
from simulate.temporal.activities import hosted_harness_gateway as gateway_activities
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessAttemptInput,
    HostedHarnessLaunchFailureInput,
)


def _make_tar_gz(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            raw = data.encode("utf-8") if isinstance(data, str) else data
            info = tarfile.TarInfo(name=name)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def _tar_members(archive_bytes: bytes) -> set[str]:
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
        return {m.name.removeprefix("./") for m in tar.getmembers() if m.isfile()}


def _stub_job(
    *,
    state: str = HostedHarnessJob.State.RUNNING,
    stage: str = "generating_scenarios",
    payload: dict | None = None,
    environment_id=None,
    scenario_count: int = 2,
    current_attempt_number: int = 1,
    cancel_requested_at=None,
    cancel_reason: str | None = None,
    deleted: bool = False,
    failure: dict | None = None,
) -> SimpleNamespace:
    now = timezone.now()
    job_id = uuid.uuid4()
    org_id = uuid.uuid4()
    return SimpleNamespace(
        id=job_id,
        name="",
        run_id=uuid.uuid4(),
        organization_id=org_id,
        organization=SimpleNamespace(id=org_id),
        workspace_id=uuid.uuid4(),
        environment_id=environment_id,
        fix_run_id=None,
        agent_version_id=None,
        assembled_bundle_id=None,
        run_test_id=None,
        test_execution_id=None,
        environment_version_id=None,
        schema_version="futureagi.harness-job.v1",
        state=state,
        current_stage=stage,
        scenario_count=scenario_count,
        completed_count=0,
        failed_count=0,
        current_attempt_number=current_attempt_number,
        credentials_revoked_through=0,
        cancel_requested_at=cancel_requested_at,
        cancel_reason=cancel_reason,
        cancel_confirmed_at=None,
        cancel_confirmed_by="",
        deleted=deleted,
        deleted_at=None,
        failure=failure,
        terminal_at=None,
        content_updated_at=now,
        updated_at=now,
        deadline_at=now + timedelta(hours=1),
        stage_outputs=[],
        payload=payload
        if payload is not None
        else {
            "source": {"kind": "github", "repository": "acme/agent"},
            "agent": {"connector": "http", "config": {}, "secret_refs": {}},
            "runtime": {"parallelism": 1, "max_duration_seconds": 3600},
            "security": {"allowed_egress_domains": []},
            "metadata": {},
        },
        save=MagicMock(),
        refresh_from_db=MagicMock(),
    )


def _stub_attempt(
    job: SimpleNamespace,
    *,
    attempt_number: int = 1,
    provider_ref: str = "sbx-1",
    state: str = HostedHarnessAttempt.State.RUNNING,
    terminal_stage: str = "",
    terminal_reason: str | None = None,
    terminal_failure: dict | None = None,
    terminal_event_received: bool = False,
    manifest_acked: bool = False,
    cleanup_verified_at=None,
) -> SimpleNamespace:
    now = timezone.now()
    return SimpleNamespace(
        id=uuid.uuid4(),
        job_id=job.id,
        job=job,
        attempt_number=attempt_number,
        provider_ref=provider_ref,
        state=state,
        terminal_stage=terminal_stage,
        terminal_reason=terminal_reason,
        terminal_failure=terminal_failure,
        terminal_event_received=terminal_event_received,
        manifest_acked=manifest_acked,
        cleanup_verified_at=cleanup_verified_at,
        diagnostics_object_key=None,
        diagnostics_error="",
        diagnostics_size=0,
        diagnostics_final=False,
        diagnostics_sha256="",
        diagnostics_captured_at=None,
        effective_parallelism=None,
        degrade_reasons=[],
        created_at=now,
        heartbeat_at=now,
        save=MagicMock(),
        refresh_from_db=MagicMock(),
    )


def _mock_job_manager(locked_job: SimpleNamespace) -> MagicMock:
    mgr = MagicMock()
    mgr.get.return_value = locked_job
    mgr.select_for_update.return_value.get.return_value = locked_job
    mgr.select_for_update.return_value.filter.return_value.first.return_value = (
        locked_job
    )
    mgr.filter.return_value.first.return_value = locked_job
    mgr.filter.return_value.update.return_value = 1
    mgr.filter.return_value.values.return_value.first.return_value = {
        "deleted": locked_job.deleted,
        "cancel_requested_at": locked_job.cancel_requested_at,
        "state": locked_job.state,
    }
    return mgr


# ---------------------------------------------------------------------------
# 1. Artifact inspection & resume stage inference
# ---------------------------------------------------------------------------


class TestArtifactInspectionAndResumeStage:
    def test_world_detection_requires_canonical_manifest_json(self):
        # Legacy/non-canonical files must NOT count as a saved world.
        non_canonical = _make_tar_gz(
            {
                "./contract.json": '{"agent_name": "a"}',
                "./world.sqlite": b"SQLite format 3\x00",
                "./actors.json": '[{"id": "a1"}]',
                "./simulator_prompt.md": "You are a customer.",
                "./sub_goals.json": '["sg1"]',
                "./world/state.json": '{"ok": true}',
            }
        )
        assert cp.inspect_checkpoint_artifacts(non_canonical) == {
            "has_contract": True,
            "has_world": False,
            "has_scenarios": False,
        }
        assert cp.infer_resume_stage(non_canonical) == "world"

        # Canonical ALK world.snapshot.saved() manifest.json at authoring root counts.
        canonical = _make_tar_gz(
            {
                "./contract.json": '{"agent_name": "a"}',
                "./manifest.json": '{"schema_version": "1"}',
            }
        )
        assert cp.inspect_checkpoint_artifacts(canonical) == {
            "has_contract": True,
            "has_world": True,
            "has_scenarios": False,
        }
        assert cp.infer_resume_stage(canonical) == "scenarios"

    def test_invalid_or_empty_contract_and_manifest_rejected(self):
        bad_contract_cases = [
            b"",
            b"{truncated",
            b"[]",
            b"{}",
            b"null",
        ]
        for body in bad_contract_cases:
            archive = _make_tar_gz(
                {
                    "./contract.json": body,
                    "./manifest.json": '{"ok": true}',
                }
            )
            artifacts = cp.inspect_checkpoint_artifacts(archive)
            assert artifacts["has_contract"] is False
            assert cp.infer_resume_stage(archive) == "start"

        bad_manifest = _make_tar_gz(
            {
                "./contract.json": '{"agent_name": "a"}',
                "./manifest.json": "{not-json",
            }
        )
        assert cp.inspect_checkpoint_artifacts(bad_manifest)["has_world"] is False
        assert cp.infer_resume_stage(bad_manifest) == "world"

    def test_scenarios_complete_checks_files_and_count_for_name_and_scenario_key(self):
        complete_name = _make_tar_gz(
            {
                "./contract.json": '{"agent_name": "a"}',
                "./manifest.json": '{"v": 1}',
                "./scenarios.json": '[{"name": "s1"}, {"name": "s2"}]',
                "./scenarios/s1/scenario.json": '{"name": "s1"}',
                "./scenarios/s2/scenario.json": '{"name": "s2"}',
            }
        )
        assert (
            cp.infer_resume_stage(complete_name, expected_scenarios=2) == "validation"
        )
        # Partial checkpoints clamp "checks" to "validation" (no frozen authoring archive).
        assert (
            cp.infer_resume_stage(
                complete_name, requested_stage="checks", expected_scenarios=2
            )
            == "validation"
        )
        # Fewer scenarios than expected must NOT claim validation.
        assert cp.infer_resume_stage(complete_name, expected_scenarios=3) == "scenarios"

        complete_key = _make_tar_gz(
            {
                "./contract.json": '{"agent_name": "a"}',
                "./manifest.json": '{"v": 1}',
                "./scenarios.json": '[{"scenario_key": "sc_1"}]',
                "./scenarios/sc_1/scenario.json": '{"scenario_key": "sc_1"}',
            }
        )
        assert cp.infer_resume_stage(complete_key, expected_scenarios=1) == "validation"


# ---------------------------------------------------------------------------
# 2. Pack command deduplication, tar exit-1, per-attempt path, timeout bounds
# ---------------------------------------------------------------------------


class TestPackSandboxCheckpoint:
    def test_authoring_pack_command_matches_reviewed_build_tar(self):
        assert cp.authoring_pack_command("/tmp/reviewed-build.tar.gz") == (
            "umask 077 && tar --exclude=./cost.json --exclude=__pycache__ "
            "-czf /tmp/reviewed-build.tar.gz -C /work/authoring ."
        )

    def test_accepts_gnu_tar_exit_1_uses_per_attempt_path_and_bounded_timeouts(self):
        archive = _make_tar_gz({"./contract.json": '{"agent": "ok"}'})
        job = _stub_job()
        attempt = _stub_attempt(job, attempt_number=3)
        calls: list[tuple[str, str, int | None]] = []

        def fake_exec(cmd: str, timeout: int | None = None):
            calls.append(("exec", cmd, timeout))
            return SimpleNamespace(exit_code=1)

        def fake_download(path: str, timeout: int | None = None):
            calls.append(("download", path, timeout))
            return archive

        sandbox = SimpleNamespace(
            process=SimpleNamespace(exec=fake_exec),
            fs=SimpleNamespace(download_file=fake_download),
        )

        body = cp.pack_sandbox_checkpoint(
            sandbox, attempt, pack_timeout=30, download_timeout=30
        )
        assert body == archive
        assert len(calls) == 2
        exec_cmd, exec_timeout = calls[0][1], calls[0][2]
        dl_path, dl_timeout = calls[1][1], calls[1][2]

        assert "--warning=no-file-changed" in exec_cmd
        assert "/tmp/build-checkpoint.tar.gz" not in exec_cmd
        assert re.fullmatch(r"/tmp/build-checkpoint-a3-[0-9a-f]{8}\.tar\.gz", dl_path)
        assert dl_path in exec_cmd
        assert exec_timeout == 30
        assert dl_timeout == 30

        # A second call creates a distinct temp path (no shared path collisions).
        calls.clear()
        cp.pack_sandbox_checkpoint(sandbox, attempt)
        assert calls[1][1] != dl_path
        assert calls[0][2] == cp._PACK_TIMEOUT_SECONDS
        assert calls[1][2] == cp._DOWNLOAD_TIMEOUT_SECONDS
        assert cp._PACK_TIMEOUT_SECONDS + cp._DOWNLOAD_TIMEOUT_SECONDS <= 90

    @pytest.mark.parametrize("exit_code", [2, 3, None])
    def test_rejects_non_zero_or_one_tar_exit_codes(self, exit_code):
        job = _stub_job()
        attempt = _stub_attempt(job, attempt_number=1)
        result = SimpleNamespace(exit_code=exit_code) if exit_code is not None else None
        sandbox = SimpleNamespace(
            process=SimpleNamespace(exec=lambda *_a, **_kw: result),
            fs=SimpleNamespace(
                download_file=MagicMock(side_effect=AssertionError("must not download"))
            ),
        )
        assert cp.pack_sandbox_checkpoint(sandbox, attempt) is None


# ---------------------------------------------------------------------------
# 3. Stop checkpoint: pre-cleaning_up stage + signal guest BEFORE tar
# ---------------------------------------------------------------------------


class TestStopCheckpointOrderAndStage:
    def test_cancel_signals_guest_before_tarring_and_preserves_pre_cancel_stage(self):
        job = _stub_job(
            state=HostedHarnessJob.State.RUNNING,
            stage="generating_scenarios",
            current_attempt_number=2,
        )
        attempt = _stub_attempt(job, attempt_number=2, provider_ref="sbx-stop-1")
        archive = _make_tar_gz(
            {
                "./contract.json": '{"agent": "ok"}',
                "./manifest.json": '{"v": 1}',
            }
        )
        order: list[str] = []
        saved_calls: list[dict] = []

        def fake_request_cancellation(j, reason, *, unless=None):
            # A Stop of the job is never outdated by an attempt.
            assert unless is None
            order.append("request_cancellation")
            j.current_stage = HostedHarnessJob.State.CLEANING_UP
            j.state = HostedHarnessJob.State.CLEANING_UP
            j.cancel_reason = reason
            j.cancel_requested_at = timezone.now()
            return j

        def fake_upload(body, path):
            assert path == "/run/futureagi/cancel.json"
            order.append("upload_cancel")

        def fake_exec(cmd, timeout=None):
            if "pkill" in cmd:
                order.append("signal_guest")
                assert "pkill -TERM -f '[f]i.alk.harness.hosted_entrypoint'" in cmd
                assert "hosted_authoring_entrypoint" in cmd
                return SimpleNamespace(exit_code=0)
            if "tar " in cmd:
                order.append("pack_tar")
                assert timeout == cp._CANCEL_PACK_TIMEOUT_SECONDS
                return SimpleNamespace(exit_code=1)
            raise AssertionError(f"unexpected exec: {cmd}")

        def fake_download(path, timeout=None):
            order.append("download_tar")
            assert timeout == cp._CANCEL_DOWNLOAD_TIMEOUT_SECONDS
            assert f"/tmp/build-checkpoint-a{attempt.attempt_number}-" in path
            return archive

        sandbox = SimpleNamespace(
            fs=SimpleNamespace(upload_file=fake_upload, download_file=fake_download),
            process=SimpleNamespace(exec=fake_exec),
        )
        gateway = object.__new__(HostedHarnessGateway)
        gateway._provider_error = None
        gateway.client = SimpleNamespace(name="e2b", get=lambda _ref: sandbox)
        gateway._await_guest_seal = lambda _a, **_kw: order.append("seal")
        gateway._await_guest_exit = lambda _a, _sbx, _deadline: order.append("exit")
        gateway._delete_and_record = lambda _a, **_kw: order.append("delete") or job

        attempt_mgr = MagicMock()
        attempt_mgr.filter.return_value.first.return_value = attempt

        def fake_save_partial(j, body, *, failed_stage, attempt_number, reason):
            order.append("save_checkpoint")
            saved_calls.append(
                {
                    "failed_stage": failed_stage,
                    "attempt_number": attempt_number,
                    "reason": reason,
                    "size": len(body),
                }
            )
            return {"resume_stage": "scenarios"}

        with (
            patch(
                "simulate.services.hosted_harness_gateway.request_cancellation",
                side_effect=fake_request_cancellation,
            ),
            patch.object(HostedHarnessAttempt, "no_workspace_objects", attempt_mgr),
            patch(
                "simulate.services.phone_telephony.cleanup_hosted_phone_rooms",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_build_checkpoint.save_partial_failure_checkpoint",
                side_effect=fake_save_partial,
            ),
            patch(
                "simulate.services.harness_versioning.assembly.release_certify_claim_best_effort"
            ),
            patch("simulate.services.harness_cancel.confirm_cancel"),
        ):
            gateway.cancel(job, reason=USER_CANCELED, await_seal=True)

        assert order == [
            "request_cancellation",
            "upload_cancel",
            "signal_guest",
            "seal",
            "exit",
            "pack_tar",
            "download_tar",
            "save_checkpoint",
            "delete",
        ]
        assert saved_calls == [
            {
                "failed_stage": "generating_scenarios",
                "attempt_number": 2,
                "reason": "canceled",
                "size": len(archive),
            }
        ]

    def test_cancel_when_already_cleaning_up_falls_back_to_stopped_stage_of_checkpoint(
        self,
    ):
        # When HTTP cancel already set current_stage="cleaning_up" before the cancel
        # activity runs, save_partial_failure_checkpoint must record the inferred stage
        # ("generating_scenarios"), never "cleaning_up".
        job = _stub_job(
            state=HostedHarnessJob.State.CLEANING_UP,
            stage=HostedHarnessJob.State.CLEANING_UP,
        )
        archive = _make_tar_gz(
            {
                "./contract.json": '{"agent": "ok"}',
                "./manifest.json": '{"v": 1}',
            }
        )
        mgr = _mock_job_manager(job)
        with (
            patch.object(HostedHarnessJob, "no_workspace_objects", mgr),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.on_commit",
                side_effect=lambda fn: fn(),
            ),
            patch(
                "simulate.services.harness_versioning.archives.put_archive",
                return_value=None,
            ),
        ):
            descriptor = cp.save_partial_failure_checkpoint(
                job,
                archive,
                failed_stage=None,
                attempt_number=1,
                reason="canceled",
            )
        assert descriptor is not None
        assert descriptor["resume_stage"] == "scenarios"
        assert descriptor["failed_stage"] == "generating_scenarios"


# ---------------------------------------------------------------------------
# 4. Park checkpoint: idempotency, round cap, cancel race, upload fallback,
#    read_input_needed narrowing, sanitize_input_request sensitivity
# ---------------------------------------------------------------------------


class TestParkBuildForInputLifecycle:
    def _input_request(self, resume_stage: str = "validation") -> dict:
        return {
            "reason_code": "target_runtime_configuration_missing",
            "failed_stage": "validating_environment",
            "resume_stage": resume_stage,
            "summary": "Missing STRIPE_API_KEY",
            "fields": [
                {
                    "key": "STRIPE_API_KEY",
                    "kind": "secret",
                    "label": "STRIPE_API_KEY",
                    "required": True,
                    "sensitive": False,  # must be forced True by sanitize_input_request
                },
                {
                    "key": "GOOGLE_APPLICATION_CREDENTIALS_JSON",
                    "kind": "file",
                    "label": "GCP SA JSON",
                    "required": True,
                    "sensitive": False,  # must be forced True
                },
            ],
        }

    def test_sanitize_input_request_forces_sensitive_for_secret_and_file(self):
        sanitized = cp.sanitize_input_request(self._input_request())
        assert sanitized is not None
        assert [f["sensitive"] for f in sanitized["fields"]] == [True, True]

    def test_park_is_idempotent_for_same_attempt_without_incrementing_rounds(self):
        job = _stub_job(state=HostedHarnessJob.State.RUNNING)
        archive = _make_tar_gz(
            {
                "./contract.json": '{"agent": "ok"}',
                "./manifest.json": '{"v": 1}',
            }
        )
        mgr = _mock_job_manager(job)
        conv_mgr = MagicMock()
        uploads: list[str] = []

        with (
            patch.object(HostedHarnessJob, "no_workspace_objects", mgr),
            patch.object(HostedHarnessConversation, "no_workspace_objects", conv_mgr),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.on_commit",
                side_effect=lambda fn: fn(),
            ),
            patch(
                "simulate.services.harness_versioning.archives.put_archive",
                side_effect=lambda key, _body: uploads.append(key),
            ),
        ):
            first = cp.park_build_for_input(
                job, archive, self._input_request("scenarios"), attempt_number=2
            )
            assert first.state == HostedHarnessJob.State.PARKED
            assert cp.build_checkpoint_of(first)["rounds"] == 1
            assert len(uploads) == 1

            # Retry of the same attempt returns idempotently without re-uploading or bumping rounds.
            second = cp.park_build_for_input(
                first, archive, self._input_request("scenarios"), attempt_number=2
            )
            assert second is first
            assert cp.build_checkpoint_of(second)["rounds"] == 1
            assert len(uploads) == 1

    def test_try_park_skips_repack_when_already_parked_for_attempt(self):
        job = _stub_job(
            state=HostedHarnessJob.State.PARKED,
            stage=cp.AWAITING_USER_INPUT_STAGE,
            payload={
                "metadata": {
                    cp.BUILD_CHECKPOINT_KEY: {
                        "reason": "needs_input",
                        "attempt_number": 2,
                        "rounds": 1,
                        "input_request": {"reason_code": "x", "summary": "y"},
                    }
                }
            },
        )
        attempt = _stub_attempt(job, attempt_number=2)
        gateway = object.__new__(HostedHarnessGateway)
        gateway.client = MagicMock()
        gateway._delete_and_record = MagicMock(return_value=job)

        with (
            patch(
                "simulate.services.harness_build_checkpoint.read_input_needed",
                side_effect=AssertionError("must not re-read"),
            ),
            patch(
                "simulate.services.harness_build_checkpoint.pack_sandbox_checkpoint",
                side_effect=AssertionError("must not re-pack"),
            ),
        ):
            settled = gateway._try_park_build_for_input(attempt, cp.EXIT_NEEDS_INPUT)

        assert settled is job
        gateway.client.get.assert_not_called()
        gateway._delete_and_record.assert_called_once_with(attempt, retry_pending=False)

    def test_try_park_re_raises_transient_sandbox_error_on_exit_79(self):
        job = _stub_job(state=HostedHarnessJob.State.RUNNING)
        attempt = _stub_attempt(job, attempt_number=1, provider_ref="sbx-79")
        gateway = object.__new__(HostedHarnessGateway)

        gateway.client = SimpleNamespace(
            get=MagicMock(side_effect=SandboxProviderError("transient 502"))
        )
        with pytest.raises(SandboxProviderError):
            gateway._try_park_build_for_input(attempt, cp.EXIT_NEEDS_INPUT)

        # Non-79 probe degrades cleanly to None so standard failure handling runs.
        assert gateway._try_park_build_for_input(attempt, 1) is None

        # Missing sandbox returns None cleanly even on exit 79.
        gateway.client = SimpleNamespace(
            get=MagicMock(side_effect=SandboxNotFoundError("gone"))
        )
        assert gateway._try_park_build_for_input(attempt, cp.EXIT_NEEDS_INPUT) is None

    def test_park_enforces_round_cap_and_deletes_old_checkpoint(self):
        job = _stub_job(state=HostedHarnessJob.State.RUNNING)
        old_key = f"{cp.CHECKPOINT_KEY_ROOT}/{job.organization_id}/{job.id}/old.tar.gz"
        job.payload["metadata"][cp.BUILD_CHECKPOINT_KEY] = {
            "object_key": old_key,
            "rounds": cp.MAX_BUILD_INPUT_ROUNDS,
            "attempt_number": 5,
            "reason": "needs_input",
        }
        mgr = _mock_job_manager(job)
        removed: list[str] = []

        with (
            patch.object(HostedHarnessJob, "no_workspace_objects", mgr),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.on_commit",
                side_effect=lambda fn: fn(),
            ),
            patch(
                "simulate.services.harness_releases._remove",
                side_effect=removed.append,
            ),
        ):
            failed = cp.park_build_for_input(
                job, None, self._input_request(), attempt_number=6
            )

        assert failed.state == HostedHarnessJob.State.FAILED
        assert failed.failure["code"] == "build_input_rounds_exceeded"
        assert failed.failure["retryable"] is False
        assert cp.build_checkpoint_of(failed) is None
        assert removed == [old_key]

    def test_park_handles_cancel_race_and_removes_uploaded_orphan(self):
        job = _stub_job(state=HostedHarnessJob.State.RUNNING)
        canceled_in_lock = _stub_job(
            state=HostedHarnessJob.State.CLEANING_UP,
            cancel_requested_at=timezone.now(),
            cancel_reason=USER_CANCELED,
        )
        canceled_in_lock.id = job.id
        canceled_in_lock.organization_id = job.organization_id

        mgr = MagicMock()
        mgr.get.return_value = job
        mgr.select_for_update.return_value.get.return_value = canceled_in_lock
        archive = _make_tar_gz({"./contract.json": '{"a": 1}'})
        uploaded: list[str] = []
        removed: list[str] = []

        with (
            patch.object(HostedHarnessJob, "no_workspace_objects", mgr),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.on_commit",
                side_effect=lambda fn: fn(),
            ),
            patch(
                "simulate.services.harness_versioning.archives.put_archive",
                side_effect=lambda key, _b: uploaded.append(key),
            ),
            patch(
                "simulate.services.harness_releases._remove",
                side_effect=removed.append,
            ),
        ):
            result = cp.park_build_for_input(
                job, archive, self._input_request("world"), attempt_number=1
            )

        assert result is canceled_in_lock
        assert result.state == HostedHarnessJob.State.CLEANING_UP
        assert uploaded and removed == uploaded

    @pytest.mark.parametrize(
        ("key", "removed_with_it"),
        [
            ("{root}/{org}/{job}/old.tar.gz", True),
            ("{root}/{org}/{other}/old.tar.gz", False),
            ("{root}/{other}/{job}/old.tar.gz", False),
            ("harness-authoring/{org}/{job}/old.tar.gz", False),
            ("{root}/{org}/{job}/../{other}/old.tar.gz", False),
        ],
    )
    @pytest.mark.parametrize("step", ["park", "partial_save", "start_over"])
    def test_a_replaced_checkpoint_is_removed_only_when_stored_for_this_job(
        self, step, key, removed_with_it
    ):
        from simulate.services.harness_build_retry import _prepare_resume_metadata

        job = _stub_job(state=HostedHarnessJob.State.RUNNING)
        old_key = key.format(
            root=cp.CHECKPOINT_KEY_ROOT,
            org=job.organization_id,
            job=job.id,
            other=uuid.uuid4(),
        )
        job.payload["metadata"][cp.BUILD_CHECKPOINT_KEY] = {
            "object_key": old_key,
            "rounds": 1,
            "attempt_number": 1,
        }
        archive = _make_tar_gz({"./contract.json": '{"a": 1}'})
        removed: list[str] = []

        with (
            patch.object(
                HostedHarnessJob, "no_workspace_objects", _mock_job_manager(job)
            ),
            patch.object(HostedHarnessConversation, "no_workspace_objects"),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.on_commit",
                side_effect=lambda fn: fn(),
            ),
            patch("simulate.services.harness_versioning.archives.put_archive"),
            patch(
                "simulate.services.harness_releases._remove",
                side_effect=removed.append,
            ),
        ):
            if step == "park":
                parked = cp.park_build_for_input(
                    job, archive, self._input_request("world"), attempt_number=2
                )
                assert parked.state == HostedHarnessJob.State.PARKED
            elif step == "partial_save":
                assert cp.save_partial_failure_checkpoint(
                    job, archive, failed_stage="queued", attempt_number=2
                )
            else:
                payload, orphan = _prepare_resume_metadata(
                    job, point="start", start_over=True
                )
                assert cp.BUILD_CHECKPOINT_KEY not in payload["metadata"]
                removed.extend([orphan] if orphan else [])

        assert removed == ([old_key] if removed_with_it else [])

    def test_park_upload_error_falls_back_to_start_without_raising(self):
        job = _stub_job(state=HostedHarnessJob.State.RUNNING)
        archive = _make_tar_gz(
            {
                "./contract.json": '{"agent": "ok"}',
                "./manifest.json": '{"v": 1}',
            }
        )
        mgr = _mock_job_manager(job)
        conv_mgr = MagicMock()

        with (
            patch.object(HostedHarnessJob, "no_workspace_objects", mgr),
            patch.object(HostedHarnessConversation, "no_workspace_objects", conv_mgr),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "simulate.services.harness_versioning.archives.put_archive",
                side_effect=RuntimeError("S3 unavailable"),
            ),
        ):
            parked = cp.park_build_for_input(
                job, archive, self._input_request("scenarios"), attempt_number=1
            )

        assert parked.state == HostedHarnessJob.State.PARKED
        descriptor = cp.build_checkpoint_of(parked)
        assert descriptor is not None
        assert descriptor["object_key"] is None
        assert descriptor["resume_stage"] == "start"
        assert descriptor["input_request"]["resume_stage"] == "start"

    def test_read_input_needed_ignores_missing_files_but_propagates_transport_errors(
        self,
    ):
        missing_sandbox = SimpleNamespace(
            fs=SimpleNamespace(
                download_file=MagicMock(
                    side_effect=[
                        SandboxFileNotFoundError("not found"),
                        SandboxNotFoundError("gone"),
                    ]
                )
            )
        )
        assert cp.read_input_needed(missing_sandbox) is None

        flaky_sandbox = SimpleNamespace(
            fs=SimpleNamespace(
                download_file=MagicMock(
                    side_effect=SandboxProviderError("transient 502")
                )
            )
        )
        with pytest.raises(SandboxProviderError):
            cp.read_input_needed(flaky_sandbox)


# ---------------------------------------------------------------------------
# 5. Partial save on failure AND on retry_pending
# ---------------------------------------------------------------------------


class TestPartialCheckpointOnFailureAndRetryPending:
    @pytest.mark.parametrize("retry_pending_budget", [True, False])
    def test_reconcile_captures_partial_checkpoint_even_when_retry_pending(
        self, retry_pending_budget
    ):
        job = _stub_job(
            state=HostedHarnessJob.State.RUNNING,
            stage="generating_scenarios",
            current_attempt_number=1,
        )
        attempt = _stub_attempt(
            job, attempt_number=1, provider_ref="sbx-crash-1", terminal_stage=""
        )
        gateway = object.__new__(HostedHarnessGateway)
        gateway.client = SimpleNamespace(name="e2b")
        gateway.inspect = MagicMock(
            return_value={
                "exit_code": 1,
                "logs": "killed by OOM",
                "process_logs": "",
                "refusal_file": None,
            }
        )
        gateway._keep_delivered_results = MagicMock(return_value=False)
        gateway._failure_record = MagicMock(return_value=None)
        gateway._should_retry = MagicMock(return_value=retry_pending_budget)
        gateway._try_park_build_for_input = MagicMock(return_value=None)
        gateway._capture_partial_failure_checkpoint = MagicMock()
        settled_job = _stub_job(
            state=(
                HostedHarnessJob.State.RETRY_WAIT
                if retry_pending_budget
                else HostedHarnessJob.State.FAILED
            )
        )
        gateway._delete_and_record = MagicMock(return_value=settled_job)

        with (
            patch(
                "simulate.services.harness_versioning.validation.overdue",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_versioning.validation.certify_only",
                return_value=False,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.reviewed_builds.sourced",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_releases.adaptation_settled",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_releases.customization_settled",
                return_value=False,
            ),
            patch(
                "simulate.services.public_benchmark_runtime.e2b_jobs.benchmark_job_settled",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_releases.adaptation_of", return_value=None
            ),
            patch("simulate.services.harness_designs.design_of", return_value=None),
            patch(
                "simulate.services.harness_releases.customization_of",
                return_value=None,
            ),
            patch(
                "simulate.services.public_benchmark_runtime.e2b_jobs.benchmark_job_of",
                return_value=None,
            ),
        ):
            result = gateway.reconcile_completed(attempt)

        assert result is settled_job
        gateway._capture_partial_failure_checkpoint.assert_called_once_with(attempt)
        gateway._delete_and_record.assert_called_once_with(
            attempt, retry_pending=retry_pending_budget
        )

    def test_save_partial_failure_checkpoint_logs_when_dropping_invalid_archive(self):
        job = _stub_job(state=HostedHarnessJob.State.FAILED)
        with patch.object(cp.logger, "warning") as mock_warn:
            result = cp.save_partial_failure_checkpoint(
                job,
                b"not-a-valid-tar-gz",
                failed_stage="generating_environment",
                attempt_number=1,
            )
        assert result is None
        mock_warn.assert_called_once()
        assert mock_warn.call_args.args[0] == "build_partial_checkpoint_invalid"


# ---------------------------------------------------------------------------
# 6. record_cleanup exemption for parked builds
# ---------------------------------------------------------------------------


class TestRecordCleanupParkedExemption:
    def test_record_cleanup_keeps_parked_build_in_parked_state(self):
        job = _stub_job(
            state=HostedHarnessJob.State.PARKED,
            stage=cp.AWAITING_USER_INPUT_STAGE,
            payload={
                "metadata": {
                    cp.BUILD_CHECKPOINT_KEY: {
                        "reason": "needs_input",
                        "attempt_number": 1,
                        "input_request": {"reason_code": "missing", "summary": "need"},
                    }
                }
            },
        )
        attempt = _stub_attempt(
            job, attempt_number=1, provider_ref="sbx-park", terminal_stage="failed"
        )
        attempt_mgr = MagicMock()
        attempt_mgr.values_list.return_value.get.return_value = job.id
        attempt_mgr.select_for_update.return_value.get.return_value = attempt
        job_mgr = _mock_job_manager(job)

        with (
            patch(
                "simulate.services.hosted_harness.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch("simulate.services.hosted_harness.transaction.on_commit"),
            patch.object(HostedHarnessAttempt, "no_workspace_objects", attempt_mgr),
            patch.object(HostedHarnessJob, "no_workspace_objects", job_mgr),
            patch(
                "simulate.services.hosted_harness.HostedHarnessCleanupReceipt.no_workspace_objects.get_or_create"
            ),
            patch("simulate.services.sandbox_admission.release_slot_by_provider_ref"),
            patch("simulate.services.harness_usage.record_sandbox_runtime"),
            patch(
                "simulate.services.harness_releases.adaptation_settled",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_releases.customization_settled",
                return_value=False,
            ),
            patch(
                "simulate.services.public_benchmark_runtime.e2b_jobs.benchmark_job_settled",
                return_value=False,
            ),
            patch("simulate.services.hosted_harness._settle_job") as mock_settle,
        ):
            settled = record_cleanup(
                attempt.id, provider_ref="sbx-park", verified_absent=True
            )

        assert settled.state == HostedHarnessJob.State.PARKED
        mock_settle.assert_not_called()


# ---------------------------------------------------------------------------
# 7. load_build_checkpoint: ownership, SHA-256 verification, missing fallback
# ---------------------------------------------------------------------------


class TestLoadBuildCheckpointAndFallback:
    def test_rejects_foreign_or_traversal_keys_without_downloading(self):
        job = _stub_job()
        bad_keys = [
            f"{cp.CHECKPOINT_KEY_ROOT}/{uuid.uuid4()}/{job.id}/abc.tar.gz",
            f"{cp.CHECKPOINT_KEY_ROOT}/{job.organization_id}/{uuid.uuid4()}/abc.tar.gz",
            f"other-root/{job.organization_id}/{job.id}/abc.tar.gz",
            f"{cp.CHECKPOINT_KEY_ROOT}/{job.organization_id}/{job.id}/../evil.tar.gz",
        ]
        for key in bad_keys:
            job.payload["metadata"][cp.BUILD_CHECKPOINT_KEY] = {
                "object_key": key,
                "digest": "sha256:0000",
            }
            with patch(
                "simulate.services.harness_versioning.archives.get_archive",
                side_effect=AssertionError("must not download unowned key"),
            ):
                assert cp.load_build_checkpoint(job, resume_stage="world") is None

    def test_verifies_sha256_digest_and_handles_missing_object(self):
        job = _stub_job()
        archive = _make_tar_gz(
            {
                "./contract.json": '{"ok": true}',
                "./failure.json": '{"bad": true}',
            }
        )
        digest = hashlib.sha256(archive).hexdigest()
        key = f"{cp.CHECKPOINT_KEY_ROOT}/{job.organization_id}/{job.id}/{digest}.tar.gz"
        job.payload["metadata"][cp.BUILD_CHECKPOINT_KEY] = {
            "object_key": key,
            "digest": f"sha256:{digest}",
        }

        with patch(
            "simulate.services.harness_versioning.archives.get_archive",
            return_value=archive,
        ):
            cleaned = cp.load_build_checkpoint(job, resume_stage="world")
        assert cleaned is not None
        assert _tar_members(cleaned) == {"contract.json"}

        # Tampered bytes fail SHA-256 check.
        with patch(
            "simulate.services.harness_versioning.archives.get_archive",
            return_value=archive + b"tamper",
        ):
            assert cp.load_build_checkpoint(job, resume_stage="world") is None

        # Missing object returns None cleanly.
        missing_err = S3Error(
            code="NoSuchKey",
            message="not found",
            resource=key,
            request_id="req",
            host_id="host",
            response=MagicMock(),
        )
        with patch(
            "simulate.services.harness_versioning.archives.get_archive",
            side_effect=missing_err,
        ):
            assert cp.load_build_checkpoint(job, resume_stage="world") is None

    def test_fall_back_to_start_rewrites_descriptor_and_records_event(self):
        job = _stub_job(
            payload={
                "metadata": {
                    cp.BUILD_RESUME_KEY: {"resume_stage": "scenarios"},
                    cp.BUILD_CHECKPOINT_KEY: {
                        "object_key": "harness-build-checkpoints/org/job/x.tar.gz",
                        "digest": "sha256:abc",
                        "size": 123,
                        "resume_stage": "scenarios",
                        "completed_stages": ["understand", "world"],
                    },
                }
            }
        )
        mgr = _mock_job_manager(job)
        with (
            patch.object(HostedHarnessJob, "no_workspace_objects", mgr),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.atomic",
                return_value=nullcontext(),
            ),
        ):
            cp.fall_back_to_start(job, requested_stage="scenarios")

        meta = job.payload["metadata"]
        assert meta[cp.BUILD_RESUME_KEY]["resume_stage"] == "start"
        assert meta[cp.BUILD_RESUME_KEY]["fell_back_from"] == "scenarios"
        assert meta[cp.BUILD_CHECKPOINT_KEY]["resume_stage"] == "start"
        assert meta[cp.BUILD_CHECKPOINT_KEY]["object_key"] is None
        assert meta[cp.BUILD_CHECKPOINT_KEY]["completed_stages"] == []

        attempt = _stub_attempt(job, attempt_number=2)
        event_mgr = MagicMock()
        with patch.object(HostedHarnessEvent, "no_workspace_objects", event_mgr):
            cp.record_checkpoint_fallback_event(attempt, requested_stage="scenarios")
        event_mgr.get_or_create.assert_called_once()
        kwargs = event_mgr.get_or_create.call_args.kwargs
        assert kwargs["event_id"] == f"cp-fallback-{attempt.id}"
        assert kwargs["defaults"]["sequence"] == 0
        assert kwargs["defaults"]["event_type"] == "checkpoint_fallback"
        assert kwargs["defaults"]["payload"]["requested_stage"] == "scenarios"
        assert kwargs["defaults"]["payload"]["resume_stage"] == "start"


# ---------------------------------------------------------------------------
# 8. Checkpoint cleanup on completion, terminal non-retryable failure & delete
# ---------------------------------------------------------------------------


class TestCheckpointCleanupOnTerminalAndDelete:
    def test_should_delete_predicate_keeps_retryable_and_deletes_terminal(self):
        def _job_with_cp(**kw):
            j = _stub_job(**kw)
            j.payload["metadata"][cp.BUILD_CHECKPOINT_KEY] = {
                "object_key": f"{cp.CHECKPOINT_KEY_ROOT}/{j.organization_id}/{j.id}/x.tar.gz"
            }
            return j

        # Completed -> delete
        assert cp.should_delete_build_checkpoint_on_terminal(
            _job_with_cp(state=HostedHarnessJob.State.COMPLETED)
        )
        # Non-retryable terminal failure -> delete
        assert cp.should_delete_build_checkpoint_on_terminal(
            _job_with_cp(
                state=HostedHarnessJob.State.FAILED,
                failure={"code": "agent_type_unsupported", "retryable": False},
            )
        )
        # Non-user cancellation (ttl_exceeded / deleted) -> delete
        assert cp.should_delete_build_checkpoint_on_terminal(
            _job_with_cp(
                state=HostedHarnessJob.State.CANCELED,
                cancel_reason="ttl_exceeded",
            )
        )
        assert cp.should_delete_build_checkpoint_on_terminal(
            _job_with_cp(
                state=HostedHarnessJob.State.CANCELED,
                cancel_reason=DELETE_CANCEL_REASON,
            )
        )
        # User-retryable failure -> KEEP
        assert not cp.should_delete_build_checkpoint_on_terminal(
            _job_with_cp(
                state=HostedHarnessJob.State.FAILED,
                failure={"code": "authoring_runtime_validation_failed"},
            )
        )
        # User-canceled stop -> KEEP
        assert not cp.should_delete_build_checkpoint_on_terminal(
            _job_with_cp(
                state=HostedHarnessJob.State.CANCELED,
                cancel_reason=USER_CANCELED,
            )
        )

    def test_soft_delete_close_unstarted_deferred_delete_and_settle_clean_checkpoint(
        self,
    ):
        for fn_name in (
            "soft_delete",
            "close_unstarted",
            "deferred",
            "settle_nonretry",
        ):
            job = _stub_job(
                state=HostedHarnessJob.State.FAILED,
                cancel_reason=DELETE_CANCEL_REASON if fn_name == "deferred" else None,
            )
            key = f"{cp.CHECKPOINT_KEY_ROOT}/{job.organization_id}/{job.id}/cp.tar.gz"
            job.payload["metadata"][cp.BUILD_CHECKPOINT_KEY] = {"object_key": key}
            job.payload["metadata"][cp.BUILD_RESUME_KEY] = {"resume_stage": "world"}
            removed: list[str] = []

            with (
                patch(
                    "simulate.services.harness_build_checkpoint.transaction.on_commit",
                    side_effect=lambda cb: cb(),
                ),
                patch(
                    "simulate.services.harness_releases._remove",
                    side_effect=removed.append,
                ),
                patch("simulate.services.hosted_harness._hide_run_test"),
                patch(
                    "simulate.services.harness_design_review.close_open_review",
                    return_value=False,
                ),
                patch("simulate.services.hosted_harness.project_terminal_job_onto_run"),
            ):
                if fn_name == "soft_delete":
                    _soft_delete(job)
                elif fn_name == "close_unstarted":
                    _close_unstarted(job, DELETE_CANCEL_REASON)
                elif fn_name == "deferred":
                    fields = finish_deferred_delete(job)
                    assert "payload" in fields
                else:
                    attempt = _stub_attempt(
                        job,
                        terminal_stage="failed",
                        terminal_failure={"code": "fatal", "retryable": False},
                    )
                    _settle_job(job, attempt, timezone.now())

            assert removed == [key], fn_name
            assert cp.build_checkpoint_of(job) is None, fn_name
            assert cp.BUILD_RESUME_KEY not in job.payload["metadata"], fn_name

    def test_non_retryable_launch_failure_activity_cleans_checkpoint(self):
        job = _stub_job(state=HostedHarnessJob.State.QUEUED)
        key = f"{cp.CHECKPOINT_KEY_ROOT}/{job.organization_id}/{job.id}/cp.tar.gz"
        job.payload["metadata"][cp.BUILD_CHECKPOINT_KEY] = {"object_key": key}
        job.attempts = MagicMock()
        job.attempts.order_by.return_value.first.return_value = None
        mgr = _mock_job_manager(job)
        removed: list[str] = []

        async def _direct_run_db(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with (
            patch.object(gateway_activities, "_run_db", side_effect=_direct_run_db),
            patch.object(HostedHarnessJob, "no_workspace_objects", mgr),
            patch.object(
                HostedHarnessJob._base_manager,
                "select_for_update",
                mgr.select_for_update,
            ),
            patch("simulate.services.sandbox_admission.release_slot"),
            patch(
                "simulate.services.hosted_harness_gateway._release_remote_browser_semaphore_best_effort"
            ),
            patch(
                "django.db.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.on_commit",
                side_effect=lambda cb: cb(),
            ),
            patch(
                "simulate.services.harness_releases._remove",
                side_effect=removed.append,
            ),
            patch(
                "simulate.services.harness_versioning.assembly.release_certify_claim_best_effort"
            ),
            patch("simulate.services.hosted_harness.project_terminal_job_onto_run"),
        ):
            out = asyncio.run(
                gateway_activities.record_hosted_harness_launch_failure(
                    HostedHarnessLaunchFailureInput(
                        job_id=str(job.id),
                        code="sandbox_sdk_missing",
                        message="missing sdk",
                        domain="infrastructure",
                        retryable=False,
                    )
                )
            )

        assert out.state == HostedHarnessJob.State.FAILED
        assert removed == [key]
        assert cp.build_checkpoint_of(job) is None


# ---------------------------------------------------------------------------
# 9. Per-stage launch command (world, scenarios, validation, checks, fallback)
# ---------------------------------------------------------------------------


class TestPerStageLaunchCommands:
    def _run_launch_for_stage(
        self,
        *,
        resume_stage: str,
        has_frozen_authoring: bool = False,
        checkpoint_missing: bool = False,
    ) -> dict:
        archive = _make_tar_gz(
            {
                "./contract.json": '{"agent_name": "a"}',
                "./manifest.json": '{"v": 1}',
                "./scenarios.json": '[{"name": "s1"}]',
                "./scenarios/s1/scenario.json": '{"name": "s1"}',
            }
        )
        digest = hashlib.sha256(archive).hexdigest()
        job = _stub_job(
            state=HostedHarnessJob.State.QUEUED,
            stage="queued",
            scenario_count=1,
        )
        key = f"{cp.CHECKPOINT_KEY_ROOT}/{job.organization_id}/{job.id}/{digest}.tar.gz"
        if not has_frozen_authoring:
            job.payload["metadata"][cp.BUILD_CHECKPOINT_KEY] = {
                "object_key": key,
                "digest": f"sha256:{digest}",
                "resume_stage": resume_stage,
            }
            job.payload["metadata"][cp.BUILD_RESUME_KEY] = {
                "resume_stage": resume_stage
            }
        else:
            job.payload["metadata"]["authoring_object_key"] = (
                f"harness-authoring/{job.organization_id}/{job.id}/frozen.tar.gz"
            )

        attempt = _stub_attempt(job, attempt_number=2, provider_ref="sbx-launch")
        captured: dict = {
            "command": None,
            "ask_build": [],
            "uploaded_paths": [],
            "fallback_events": [],
        }

        def fake_exec_session(_session, req):
            captured["command"] = req.command
            return SimpleNamespace(cmd_id="cmd-1")

        sandbox = SimpleNamespace(
            id="sbx-launch",
            fs=SimpleNamespace(
                upload_file=lambda _b, path: captured["uploaded_paths"].append(path)
            ),
            process=SimpleNamespace(
                exec=lambda *_a, **_kw: SimpleNamespace(exit_code=0, result=""),
                create_session=lambda *_a, **_kw: None,
                execute_session_command=fake_exec_session,
            ),
        )
        gateway = object.__new__(HostedHarnessGateway)
        gateway._provider_error = None
        gateway.client = SimpleNamespace(
            name="e2b",
            runtime_name="snap-1",
            runtime_digest="sha256:snap",
            max_egress_domains=50,
            create_timeout_seconds=120,
            create=lambda _spec, **_kw: sandbox,
            renew_ttl=lambda *_a, **_kw: None,
        )
        gateway._delete_superseded_sandboxes = MagicMock()
        gateway._delete_superseded_attempts_by_ids = MagicMock()
        gateway._acquire_slot_inline_for_launch = MagicMock(return_value="slot-1")

        capability = SimpleNamespace(
            attempt=attempt,
            admitted_parallelism=1,
            document={"token": "tok"},
        )
        capacity = SimpleNamespace(
            snapshot_name="snap-1",
            snapshot_digest="sha256:snap",
            cpu_units=2,
            memory_mb=4096,
            disk_gb=20,
        )
        job_mgr = _mock_job_manager(job)

        patches = [
            patch.object(HostedHarnessJob, "no_workspace_objects", job_mgr),
            patch.object(HostedHarnessJob._base_manager, "filter", job_mgr.filter),
            patch(
                "simulate.services.hosted_harness_gateway.slot_lease_heartbeat",
                side_effect=lambda *_a, **_kw: nullcontext(),
            ),
            patch(
                "simulate.services.hosted_harness_gateway.prepare_launch_before_sandbox",
                return_value=(job, 1, []),
            ),
            patch(
                "simulate.services.hosted_harness_gateway.refresh_acquiring_lease",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.activate_slot",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.renew_slot_lease",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.launched_attempt",
                return_value=None,
            ),
            patch(
                "simulate.services.phone_telephony.refuse_while_platform_telephony_paused",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_build_checkpoint.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "simulate.services.harness_versioning.validation.certify_only",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_versioning.validation.reading_only",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_versioning.validation.proving_only",
                return_value=False,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.reviewed_builds.launch_material",
                return_value=None,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.reviewed_builds.controller_args",
                return_value="/work/job.json",
            ),
            patch(
                "simulate.services.harness_versioning.assembly.peek_certify_wait",
                return_value=None,
            ),
            patch("simulate.services.hosted_harness_gateway._mark_stage"),
            patch(
                "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
                return_value=(b"src-tar", "a" * 40),
            ),
            patch(
                "simulate.services.hosted_harness_gateway._prepare_assembly",
                return_value=(None, None),
            ),
            patch(
                "simulate.services.hosted_harness_gateway._authoring_archive_for",
                return_value=(archive if has_frozen_authoring else None),
            ),
            patch(
                "simulate.services.harness_designs.design_launch_for",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_releases.release_launch_for",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_releases.adaptation_launch_for",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_releases.customization_launch_for",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_releases.adaptation_of", return_value=None
            ),
            patch(
                "simulate.services.public_benchmark_runtime.e2b_jobs.benchmark_launch_for",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_build_checkpoint.load_build_checkpoint",
                return_value=(None if checkpoint_missing else archive),
            ),
            patch(
                "simulate.services.harness_build_checkpoint.record_checkpoint_fallback_event",
                side_effect=lambda att, *, requested_stage: captured[
                    "fallback_events"
                ].append((att.id, requested_stage)),
            ),
            patch(
                "simulate.services.hosted_harness_gateway.resolve_authored_connector",
                side_effect=lambda p, _a: p,
            ),
            patch(
                "simulate.services.hosted_harness_gateway._platform_simulator_material",
                return_value={},
            ),
            patch(
                "simulate.services.hosted_harness_gateway._extend_command_for",
                return_value=None,
            ),
            patch(
                "simulate.services.hosted_harness_gateway._seed_contract_for",
                return_value=None,
            ),
            patch("simulate.services.hosted_harness_gateway._read_connected_profile"),
            patch("simulate.services.hosted_harness_gateway._save_launch_payload"),
            patch("simulate.services.harness_agent_versions.stamp_built_commit"),
            patch(
                "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
                return_value={},
            ),
            patch("simulate.services.rl_runs.policy_launch", return_value=None),
            patch(
                "simulate.services.hosted_harness_gateway._provider_import_authoring_material",
                return_value=({}, ""),
            ),
            patch(
                "simulate.services.harness_capacity.configured_capacity",
                return_value=capacity,
            ),
            patch(
                "simulate.services.hosted_harness_gateway._resolved_egress_domains",
                return_value=set(),
            ),
            patch(
                "simulate.services.hosted_harness_gateway._authoring_egress_domains",
                return_value=set(),
            ),
            patch("simulate.services.hosted_harness_gateway._validate_egress_domains"),
            patch(
                "simulate.services.hosted_harness_gateway._validate_resolved_egress_domains",
                side_effect=lambda domains, **_kw: set(domains),
            ),
            patch(
                "simulate.services.hosted_harness_gateway._plan_observability_export",
                return_value=SimpleNamespace(
                    secrets=(), egress_domains=None, redaction_values=()
                ),
            ),
            patch(
                "simulate.services.hosted_harness_gateway._simulation_mark",
                return_value=(None, False),
            ),
            patch(
                "simulate.services.hosted_harness_gateway.prepare_dispatch_payload",
                side_effect=lambda p, *_a, **_kw: p,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.scope_dispatch_to_rerun",
                side_effect=lambda p: p,
            ),
            patch(
                "simulate.services.hosted_harness_gateway._with_used_scenario_keys",
                side_effect=lambda p, _j: p,
            ),
            patch(
                "simulate.services.hosted_harness_gateway._with_simulation_mark",
                side_effect=lambda p, _m: p,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.register_attempt",
                return_value=capability,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.scope_dispatch_to_registered",
                side_effect=lambda p, _j: p,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.HostedHarnessGateway._finish_refused_cleanup",
                return_value=None,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.HostedHarnessGateway._record_created_sandbox",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.authored_contract_data",
                return_value=None,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.ensure_conversation",
                return_value=SimpleNamespace(id=uuid.uuid4()),
            ),
            patch(
                "simulate.services.hosted_harness_gateway.HostedHarnessConversationLease.no_workspace_objects",
                MagicMock(),
            ),
            patch("simulate.services.harness_usage.record_sandbox_runtime"),
            patch("simulate.services.hosted_harness_gateway.mount_credential_files"),
            patch(
                "simulate.services.hosted_harness_gateway.activate_attempt_capability",
                return_value=capability,
            ),
            patch(
                "simulate.services.hosted_harness_gateway._alk_source_overlay",
                return_value=None,
            ),
            patch(
                "simulate.services.hosted_harness_gateway._solvability_step",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_design_review.approved_seed_key",
                return_value="",
            ),
            patch(
                "simulate.services.hosted_harness_gateway.claim_dispatch",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness_gateway._store_entrypoint_command_id"
            ),
            patch(
                "simulate.services.hosted_harness_gateway._claim_stands_after_submission",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness_gateway._resume_follow_up",
                side_effect=lambda _a, _u, resume_stage=None: captured[
                    "ask_build"
                ].append(resume_stage),
            ),
        ]
        with ExitStack() as stack:
            for ctx in patches:
                stack.enter_context(ctx)
            gateway.launch(job, endpoint_base_url="https://api.example.com")

        captured["job"] = job
        return captured

    def test_world_and_scenarios_resume_commands_and_builder_prompts(self):
        world = self._run_launch_for_stage(resume_stage="world")
        assert "--await-harness --resume-stage world" in world["command"]
        assert "/work/authoring.tar.gz" in world["uploaded_paths"]
        assert world["ask_build"] == ["world"]
        assert world["fallback_events"] == []

        scenarios = self._run_launch_for_stage(resume_stage="scenarios")
        assert "--await-harness --resume-stage scenarios" in scenarios["command"]
        assert "/work/authoring.tar.gz" in scenarios["uploaded_paths"]
        assert scenarios["ask_build"] == ["scenarios"]
        assert scenarios["fallback_events"] == []

    def test_validation_and_partial_checks_skip_builder_and_run_validation(self):
        validation = self._run_launch_for_stage(resume_stage="validation")
        assert "--resume-stage validation" in validation["command"]
        assert "--await-harness" not in validation["command"]
        assert "/work/authoring.tar.gz" in validation["uploaded_paths"]
        assert validation["ask_build"] == []

        # Legacy/stored "checks" without frozen authoring restores checkpoint and runs validation.
        checks_partial = self._run_launch_for_stage(resume_stage="checks")
        assert "--resume-stage validation" in checks_partial["command"]
        assert "--await-harness" not in checks_partial["command"]
        assert "/work/authoring.tar.gz" in checks_partial["uploaded_paths"]
        assert checks_partial["ask_build"] == []

    def test_frozen_checks_skips_authoring_and_runs_bundle_checks(self):
        frozen = self._run_launch_for_stage(
            resume_stage="checks", has_frozen_authoring=True
        )
        assert "if [ ! -f /work/authoring/contract.json ]" in frozen["command"]
        assert "--resume-stage" not in frozen["command"]
        assert frozen["ask_build"] == []

    def test_missing_checkpoint_rewrites_descriptor_to_start_and_emits_event(self):
        fallback = self._run_launch_for_stage(
            resume_stage="scenarios", checkpoint_missing=True
        )
        assert "if [ ! -f /work/authoring/contract.json ]" in fallback["command"]
        assert "--resume-stage" not in fallback["command"]
        assert "/work/authoring.tar.gz" not in fallback["uploaded_paths"]
        assert fallback["ask_build"] == [None]
        assert len(fallback["fallback_events"]) == 1
        assert fallback["fallback_events"][0][1] == "scenarios"
        meta = fallback["job"].payload["metadata"]
        assert meta[cp.BUILD_RESUME_KEY]["resume_stage"] == "start"
        assert meta[cp.BUILD_RESUME_KEY]["fell_back_from"] == "scenarios"


# ---------------------------------------------------------------------------
# 10. Failure diagnosis & redact_log_text reuse
# ---------------------------------------------------------------------------


class TestFailureDiagnosisAndRedaction:
    def test_reexport_matches_diagnosis_module(self):
        assert cp.diagnose_build_failure is diagnose_build_failure

    @pytest.mark.parametrize(
        "code_or_msg",
        [
            {"code": "runtime_node_lock_required", "message": "lockfile missing"},
            {
                "code": "authoring_runtime_validation_failed",
                "message": "BundleAuthorError: runtime_node_lock_required: add package-lock.json",
            },
            {
                "code": "runtime_node_version_unsupported",
                "message": "Node 16 is unsupported",
            },
        ],
    )
    def test_runtime_node_codes_map_to_agent_code(self, code_or_msg):
        summary = diagnose_build_failure(code_or_msg)
        assert summary is not None
        assert summary["owner"] == "agent_code"

    def test_redact_log_text_covers_all_secret_shapes_and_attempt_values(self):
        samples = [
            ("password: supersecret123", "supersecret123"),
            ('{"api_key": "spaced secret value"}', "spaced secret value"),
            ("Authorization: Basic dXNlcjpwYXNzMTIz", "dXNlcjpwYXNzMTIz"),
            ('CUSTOM_API_KEY="my quoted secret"', "my quoted secret"),
            ("postgres://alice:p@ss@word@db.internal:5432/prod", "p@ss@word"),
            ("stripe sk_live_1234567890abcdef1234", "sk_live_1234567890abcdef1234"),
            ("slack xapp-1-A01234567890abcdef", "xapp-1-A01234567890abcdef"),
            ("hook whsec_1234567890abcdef1234", "whsec_1234567890abcdef1234"),
            ("hf hf_1234567890abcdef1234", "hf_1234567890abcdef1234"),
        ]
        for raw, secret in samples:
            cleaned = redact_log_text(raw)
            assert secret not in cleaned, (raw, cleaned)
            assert "[REDACTED]" in cleaned, (raw, cleaned)

        # diagnose_build_failure merges cached attempt redaction values automatically.
        attempt_id = uuid.uuid4()
        try:
            cache_attempt_redaction_values(attempt_id, ("my-opaque-customer-secret",))
            summary = diagnose_build_failure(
                {
                    "code": "authoring_runtime_validation_failed",
                    "message": "ValueError: bad token my-opaque-customer-secret in /work/source/app.py",
                },
                attempt_id=attempt_id,
            )
            assert summary is not None
            assert "my-opaque-customer-secret" not in (
                summary["evidence_excerpt"] or ""
            )
            assert "/work/source/" not in (summary["evidence_excerpt"] or "")
            assert "[REDACTED]" in (summary["evidence_excerpt"] or "")
        finally:
            forget_attempt_redaction_values(attempt_id)


# ---------------------------------------------------------------------------
# 11. TC-08 stale cancel activity guard & serialize_job exclusions
# ---------------------------------------------------------------------------


class TestStaleCancelGuardAndSerializeJob:
    def test_cancel_activity_ignores_stale_attempt_after_resume(self):
        job = _stub_job(
            state=HostedHarnessJob.State.QUEUED,
            stage="queued",
            current_attempt_number=2,
            cancel_requested_at=None,
            cancel_reason=None,
        )
        stale_attempt = _stub_attempt(
            job,
            attempt_number=1,
            cleanup_verified_at=timezone.now(),
        )
        attempt_mgr = MagicMock()
        attempt_mgr.select_related.return_value.get.return_value = stale_attempt

        async def _direct_run_db(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with (
            patch.object(gateway_activities, "_run_db", side_effect=_direct_run_db),
            patch.object(HostedHarnessAttempt, "no_workspace_objects", attempt_mgr),
            patch(
                "simulate.services.hosted_harness_gateway.HostedHarnessGateway.cancel",
                side_effect=AssertionError("must not cancel resumed job"),
            ),
        ):
            outcome = asyncio.run(
                gateway_activities.cancel_hosted_harness_attempt(
                    HostedHarnessAttemptInput(attempt_id=str(stale_attempt.id))
                )
            )
        assert outcome.done is True
        assert outcome.state == HostedHarnessJob.State.CANCELED

    def test_gateway_cancel_stale_attempt_skips_certify_release_and_confirm(self):
        resumed_job = _stub_job(
            state=HostedHarnessJob.State.QUEUED,
            stage="queued",
            current_attempt_number=2,
            cancel_requested_at=None,
            cancel_reason=None,
        )
        stale_attempt = _stub_attempt(
            resumed_job,
            attempt_number=1,
            cleanup_verified_at=timezone.now(),
        )
        job_mgr = _mock_job_manager(resumed_job)
        attempt_mgr = MagicMock()
        attempt_mgr.filter.return_value.first.return_value = stale_attempt
        gateway = object.__new__(HostedHarnessGateway)

        with (
            patch.object(HostedHarnessJob, "no_workspace_objects", job_mgr),
            patch.object(HostedHarnessAttempt, "no_workspace_objects", attempt_mgr),
            patch(
                "simulate.services.hosted_harness_gateway.request_cancellation",
                side_effect=AssertionError("must not cancel resumed job"),
            ),
            patch(
                "simulate.services.harness_versioning.assembly.release_certify_claim_best_effort",
                side_effect=AssertionError("must not release resumed certify claim"),
            ),
            patch(
                "simulate.services.harness_cancel.confirm_cancel",
                side_effect=AssertionError("must not confirm stale cancel"),
            ),
        ):
            result = gateway.cancel(
                resumed_job,
                reason=USER_CANCELED,
                await_seal=True,
                attempt_id=stale_attempt.id,
            )

        assert result is resumed_job

    def test_parked_build_attempt_stopping_checks_both_checkpoint_and_current_attempt(
        self,
    ):
        job = _stub_job(
            current_attempt_number=2,
            payload={"metadata": {cp.BUILD_CHECKPOINT_KEY: {"attempt_number": 1}}},
        )
        mock_filter = MagicMock()
        mock_filter.return_value.exists.return_value = True
        with patch.object(HostedHarnessAttempt._base_manager, "filter", mock_filter):
            assert cp.parked_build_attempt_stopping(job) is True
        call_kwargs = mock_filter.call_args.kwargs
        assert call_kwargs["attempt_number__in"] == {1, 2}
        assert call_kwargs["cleanup_verified_at__isnull"] is True

    def test_serialize_job_excludes_process_logs_and_build_user_inputs(self):
        from simulate.models import (
            HostedHarnessExecution,
            HostedHarnessReceipt,
            HostedHarnessScenario,
            HostedHarnessStageOutput,
        )
        from simulate.services.harness_provider import serialize_job

        job = _stub_job(
            state=HostedHarnessJob.State.FAILED,
            stage="failed",
            failure={
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "message": "Runtime validation failed",
                "details": {
                    "process_logs": "SECRET_INTERNAL_PROCESS_LOG_BODY",
                    "guest_log_tail": "guest tail",
                },
            },
            payload={
                "source": {"kind": "github", "repository": "acme/agent"},
                "agent": {"connector": "http", "config": {}, "secret_refs": {}},
                "runtime": {"parallelism": 1, "cpu_units": 2},
                "metadata": {
                    cp.BUILD_USER_INPUTS_KEY: {
                        "answers": {"clarification": "internal answer"},
                        "configured_env_names": ["OPENAI_API_KEY"],
                    },
                    "test_focus": "checkout",
                },
            },
        )
        job.attempts = MagicMock()
        job.attempts.order_by.return_value.first.return_value = None

        empty_qs = MagicMock()
        empty_qs.filter.return_value.order_by.return_value.__getitem__.return_value = []
        empty_qs.filter.return_value.values_list.return_value = []
        empty_qs.filter.return_value.first.return_value = None

        with (
            patch.object(HostedHarnessStageOutput, "no_workspace_objects", empty_qs),
            patch.object(HostedHarnessScenario, "no_workspace_objects", empty_qs),
            patch.object(HostedHarnessReceipt, "no_workspace_objects", empty_qs),
            patch.object(HostedHarnessExecution, "no_workspace_objects", empty_qs),
            patch.object(HostedHarnessConversation, "no_workspace_objects", empty_qs),
            patch("simulate.services.harness_cancel.cancel_status", return_value=None),
            patch("simulate.services.harness_designs.design_phase", return_value=None),
            patch(
                "simulate.services.harness_usage.harness_consumption", return_value={}
            ),
            patch(
                "simulate.services.harness_provider.run_cost_detail", return_value={}
            ),
            patch(
                "simulate.services.harness_versioning.read.versioning_flags",
                return_value={},
            ),
            patch(
                "simulate.services.harness_versioning.upgrade_state.backfill_state",
                return_value={},
            ),
        ):
            serialized = serialize_job(job)

        dumped = json.dumps(serialized)
        assert "SECRET_INTERNAL_PROCESS_LOG_BODY" not in dumped
        assert "process_logs" not in (
            (serialized["status"]["failure"] or {}).get("details") or {}
        )
        assert cp.BUILD_USER_INPUTS_KEY not in serialized["job"]["metadata"]
        assert "internal answer" not in dumped
