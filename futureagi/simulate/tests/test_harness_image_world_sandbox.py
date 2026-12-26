"""Tests for running container-image inspection and build validation in an E2B helper sandbox."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from simulate.models import HarnessImageWorldInspection, SandboxSlot
from simulate.services import (
    harness_image_world_sandbox,
    harness_image_worlds,
    helper_sandbox,
)
from simulate.services.harness_image_world_sandbox import (
    _ECR_EGRESS_DOMAINS,
    INSPECT_DEADLINE_SECONDS,
    INSPECT_EXEC_TIMEOUT_SECONDS,
    INSPECT_SANDBOX_CPU_UNITS,
    INSPECT_SANDBOX_DISK_GB,
    INSPECT_SANDBOX_MEMORY_MB,
    INSPECT_TIMEOUT_WRAPPER_SECONDS,
    REQUEST_PATH,
    REQUEST_VERSION,
    RESPONSE_PATH,
    RESPONSE_VERSION,
    egress_domains_for_image,
    inspect_in_sandbox,
    validate_staged_in_sandbox,
)
from simulate.services.harness_image_worlds import (
    REVIEW_SECTIONS,
    SUPPORTED_RUNTIMES,
    claim_image_world_build,
    inspect_image_world,
    review_image_world,
    staged_inspection_bytes,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import _validate_resolved_egress_domains
from simulate.services.hosted_sandbox import (
    SandboxCapacityError,
    SandboxLaunchSpec,
    SandboxProviderConfigurationError,
    SandboxProviderError,
)
from simulate.tests.sandbox_reads import Oversized, reading_exec

pytestmark = pytest.mark.django_db

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
PINNED_GHCR = f"ghcr.io/acme/billing-world@{DIGEST_A}"
FINGERPRINT = "sha256:" + "f" * 64


def _oci_inspection_dict(
    *,
    image_ref: str = PINNED_GHCR,
    runtime: str = "sqlite_mcp",
    probe_source: str = "oci_registry",
    resolved_image_digest: str | None = None,
) -> dict[str, Any]:
    digest = image_ref.split("@", 1)[1] if "@" in image_ref else DIGEST_A
    resolved = resolved_image_digest if resolved_image_digest is not None else image_ref
    return {
        "image_ref": image_ref,
        "runtime": runtime,
        "probe_source": probe_source,
        "resolved_image_digest": resolved,
        "source_model": {
            "schema_version": "futureagi.source-model.v2",
            "source_digest": digest,
            "engine": "sqlite",
            "fingerprint": FINGERPRINT,
            "tables": [
                {
                    "name": "customers",
                    "primary_key": ["id"],
                    "unique_keys": [],
                    "foreign_keys": [],
                    "check_constraints": [],
                    "columns": [
                        {
                            "name": "id",
                            "logical_type": "integer",
                            "native_type": "INTEGER",
                            "nullable": False,
                            "has_default": False,
                            "default_expression": None,
                        },
                        {
                            "name": "email",
                            "logical_type": "string",
                            "native_type": "TEXT",
                            "nullable": False,
                            "has_default": False,
                            "default_expression": None,
                        },
                    ],
                }
            ],
            "actions": [
                {
                    "name": "get_customer",
                    "input_schema": {
                        "type": "object",
                        "properties": {"id": {"type": "integer"}},
                        "required": ["id"],
                        "additionalProperties": False,
                    },
                    "implementation_kind": "mcp",
                    "implementation_ref": "get_customer",
                    "effect": "read_only",
                }
            ],
        },
        "table_row_counts": {"customers": 12},
        "tool_definitions": [
            {
                "name": "get_customer",
                "description": "Fetch a customer by id",
                "parameters": {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}},
                    "required": ["id"],
                    "additionalProperties": False,
                },
                "mutates_state": False,
            }
        ],
        "personal_data": [
            {
                "table": "customers",
                "column": "email",
                "kind": "email",
                "action": "replace_with_generated_data",
            }
        ],
        "schema_sql": "CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT NOT NULL);",
        "artifact_sources": {"tables": "image", "tools": "image"},
    }


def _envelope_ok(operation: str, result: dict[str, Any]) -> bytes:
    return json.dumps(
        {
            "version": RESPONSE_VERSION,
            "operation": operation,
            "ok": True,
            "result": result,
        }
    ).encode("utf-8")


def _envelope_error(
    operation: str,
    *,
    code: str,
    message: str = "something failed",
    stage: str | None = None,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
) -> bytes:
    error: dict[str, Any] = {
        "code": code,
        "message": message,
        "retryable": retryable,
    }
    if stage is not None:
        error["stage"] = stage
    if details is not None:
        error["details"] = details
    return json.dumps(
        {
            "version": RESPONSE_VERSION,
            "operation": operation,
            "ok": False,
            "error": error,
        }
    ).encode("utf-8")


class _FakeSandbox:
    """Fake helper sandbox capturing uploads, exec calls, and deletion."""

    def __init__(
        self,
        *,
        exit_code: int = 0,
        response_body: bytes | Oversized | Exception | None = None,
        stderr: str = "",
        exec_error: Exception | None = None,
        on_exec: Any = None,
    ) -> None:
        self.id = f"sbx-{uuid.uuid4().hex[:10]}"
        self.uploads: dict[str, bytes] = {}
        self.exec_calls: list[tuple[str, dict[str, str] | None, int | None]] = []
        self.reads: list[Any] = []
        self.deleted = False
        self._files: dict[str, Any] = (
            {} if response_body is None else {RESPONSE_PATH: response_body}
        )

        def _upload(data: bytes, path: str) -> None:
            self.uploads[path] = data

        def _download(path: str, timeout: int | None = None) -> bytes:
            raise AssertionError(f"unexpected whole-file download for {path}")

        def _run(
            command: str,
            env: dict[str, str] | None = None,
            timeout: int | None = None,
            **_kwargs: Any,
        ) -> Any:
            self.exec_calls.append((command, env, timeout))
            if on_exec is not None:
                on_exec(self, command, env, timeout)
            if exec_error is not None:
                raise exec_error
            return SimpleNamespace(exit_code=exit_code, stderr=stderr, stdout="")

        self.fs = SimpleNamespace(upload_file=_upload, download_file=_download)
        self.process = SimpleNamespace(
            exec=reading_exec(self._files, _run, reads=self.reads)
        )

    def delete(self) -> None:
        self.deleted = True


class _FakeProvider:
    runtime_name = "test-e2b-template"
    create_timeout_seconds = 10

    def __init__(self, sandboxes: list[_FakeSandbox | Exception]) -> None:
        self._queue = list(sandboxes)
        self.specs: list[SandboxLaunchSpec] = []
        self.created: list[_FakeSandbox] = []

    def create(self, spec: SandboxLaunchSpec, *, timeout: int) -> _FakeSandbox:
        del timeout
        self.specs.append(spec)
        item = self._queue.pop(0)
        if isinstance(item, Exception):
            raise item
        self.created.append(item)
        return item


@pytest.fixture
def sandbox_env(settings, monkeypatch):
    settings.HARNESS_CONTAINER_IMAGE_EXECUTOR = "sandbox"
    settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS = ()
    monkeypatch.setattr(
        harness_image_worlds, "_assert_registry_host_public", lambda _ref: None
    )
    monkeypatch.setattr(
        harness_image_world_sandbox, "_alk_source_overlay", lambda: None
    )
    monkeypatch.setattr(helper_sandbox.time, "sleep", lambda _s: None)

    def install(*sandboxes: _FakeSandbox | Exception) -> _FakeProvider:
        provider = _FakeProvider(list(sandboxes))
        monkeypatch.setattr(
            harness_image_world_sandbox, "get_sandbox_provider", lambda: provider
        )
        return provider

    return install


def _assert_all_slots_released() -> None:
    live = SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.SOURCE_HELPER,
        state__in=(SandboxSlot.State.ACQUIRING, SandboxSlot.State.ACTIVE),
    ).count()
    assert live == 0


class TestSandboxInspectAndBuildClaimHappyPath:
    def test_settings_defaults_to_sandbox_executor_and_empty_extra_egress(
        self, settings
    ):
        assert settings.HARNESS_CONTAINER_IMAGE_EXECUTOR == "sandbox"
        assert settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS == ()

    def test_default_executor_is_sandbox_and_roundtrips_inspect_to_build_claim(
        self, organization, workspace, user, sandbox_env
    ):

        inspection_payload = _oci_inspection_dict(
            image_ref=PINNED_GHCR,
            runtime="sqlite_mcp",
            probe_source="oci_registry",
        )
        inspect_sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok("inspect", inspection_payload),
        )
        validate_sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok("validate_staged", {"fingerprint": FINGERPRINT}),
        )
        provider = sandbox_env(inspect_sbx, validate_sbx)

        row = inspect_image_world(
            organization,
            workspace,
            user,
            image_ref=PINNED_GHCR,
            runtime="sqlite_mcp",
            name="billing_oci_world",
            schema_sql="CREATE TABLE customers (id INTEGER PRIMARY KEY);",
        )

        # 1. Inspect saved full alk_inspection dict and oci_registry probe_source
        assert row.probe_source == "oci_registry"
        assert isinstance(row.alk_inspection, dict)
        assert row.alk_inspection["probe_source"] == "oci_registry"
        assert row.alk_inspection["image_ref"] == PINNED_GHCR
        assert len(row.tables) == 1
        assert len(row.tools) == 1
        assert staged_inspection_bytes(row)

        # Verify CLI contract for inspect
        uploaded_req = json.loads(inspect_sbx.uploads[REQUEST_PATH].decode("utf-8"))
        assert uploaded_req == {
            "version": REQUEST_VERSION,
            "operation": "inspect",
            "image_ref": PINNED_GHCR,
            "runtime": "sqlite_mcp",
            "backend": "oci",
            "deadline_seconds": INSPECT_DEADLINE_SECONDS,
            "supplied_schema_sql": "CREATE TABLE customers (id INTEGER PRIMARY KEY);",
        }
        assert len(inspect_sbx.exec_calls) == 1
        cmd, env, exec_timeout = inspect_sbx.exec_calls[0]
        assert (
            cmd == f"timeout -k 5 {INSPECT_TIMEOUT_WRAPPER_SECONDS} "
            "python -m fi.alk.harness.container_image "
            f"--request {REQUEST_PATH} --output {RESPONSE_PATH}"
        )
        assert env is None
        assert exec_timeout == INSPECT_EXEC_TIMEOUT_SECONDS
        assert inspect_sbx.deleted

        # 2. Review all 4 sections and claim build (runs validate_staged in sandbox)
        for section in REVIEW_SECTIONS:
            row = review_image_world(row, section=section, approved=True)

        build = claim_image_world_build(row)
        assert build.existing_job is None
        assert build.payload is not None
        ci_ref = build.payload["metadata"]["design"]["container_image"]
        assert ci_ref["source_model_fingerprint"] == FINGERPRINT
        assert ci_ref["image_ref"] == PINNED_GHCR
        assert build.idempotency_key.startswith(f"image-world-build:{row.id}:")

        row.refresh_from_db()
        assert row.status == HarnessImageWorldInspection.Status.BUILDING

        # Verify inspect sandbox requested 2 vCPU / 4096 MiB / 4 GiB, while
        # validate_staged kept lightweight defaults and ZERO network egress
        assert len(provider.specs) == 2
        inspect_spec = provider.specs[0]
        assert inspect_spec.cpu_units == INSPECT_SANDBOX_CPU_UNITS == 2
        assert inspect_spec.memory_mb == INSPECT_SANDBOX_MEMORY_MB == 4096
        assert inspect_spec.disk_gb == INSPECT_SANDBOX_DISK_GB == 4

        validate_spec = provider.specs[1]
        assert validate_spec.cpu_units == 1
        assert validate_spec.memory_mb == 1024
        assert validate_spec.disk_gb == 2
        assert validate_spec.allowed_domains == ()
        assert validate_spec.unrestricted_egress is False
        validate_req = json.loads(validate_sbx.uploads[REQUEST_PATH].decode("utf-8"))
        assert validate_req["version"] == REQUEST_VERSION
        assert validate_req["operation"] == "validate_staged"
        assert validate_req["staged_inspection"]["probe_source"] == "oci_registry"
        assert validate_sbx.deleted
        _assert_all_slots_released()

    def test_alk_source_overlay_is_uploaded_and_sets_pythonpath(
        self, sandbox_env, monkeypatch
    ):
        overlay_bytes = b"fake-tar-gz-bytes"
        monkeypatch.setattr(
            harness_image_world_sandbox,
            "_alk_source_overlay",
            lambda: overlay_bytes,
        )
        sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok("inspect", _oci_inspection_dict()),
        )
        sandbox_env(sbx)

        result = inspect_in_sandbox(PINNED_GHCR, "sqlite_mcp")
        assert result["image_ref"] == PINNED_GHCR
        assert sbx.uploads["/work/alk-src.tar.gz"] == overlay_bytes
        cmd, env, _timeout = sbx.exec_calls[0]
        assert cmd.startswith(
            "mkdir -p /work/alk-src && tar -xzf /work/alk-src.tar.gz -C /work/alk-src && "
        )
        assert env == {"PYTHONPATH": "/work/alk-src"}
        assert sbx.deleted
        _assert_all_slots_released()

    def test_fixture_probe_source_still_refused_at_claim(
        self, organization, workspace, user, sandbox_env
    ):
        sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok("inspect", _oci_inspection_dict()),
        )
        sandbox_env(sbx)

        row = inspect_image_world(
            organization,
            workspace,
            user,
            image_ref=PINNED_GHCR,
            runtime="sqlite_mcp",
        )
        for section in REVIEW_SECTIONS:
            row = review_image_world(row, section=section, approved=True)

        # Simulate a legacy or in-process fixture row in the DB
        HarnessImageWorldInspection.no_workspace_objects.filter(pk=row.pk).update(
            probe_source="fixture"
        )
        row.refresh_from_db()

        with pytest.raises(HostedHarnessError) as exc:
            claim_image_world_build(row)
        assert exc.value.status_code == 409
        assert exc.value.code == "fixture_build_refused"


class TestSecretHygiene:
    def test_registry_token_absent_from_command_env_logs_and_db(
        self, organization, workspace, user, sandbox_env, caplog
    ):
        secret_user = "ro-bot-user"
        secret_token = "ghp_SUPER_SECRET_SANDBOX_TOKEN_987654"
        caplog.set_level(logging.DEBUG)

        sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok("inspect", _oci_inspection_dict()),
        )
        sandbox_env(sbx)

        row = inspect_image_world(
            organization,
            workspace,
            user,
            image_ref=PINNED_GHCR,
            runtime="sqlite_mcp",
            registry_auth={"username": secret_user, "token": secret_token},
        )

        # Uploaded only into 0700 /run/futureagi request file
        req = json.loads(sbx.uploads[REQUEST_PATH].decode("utf-8"))
        assert req["registry_auth"] == {"username": secret_user, "token": secret_token}

        # Absent from command and env
        cmd, env, _timeout = sbx.exec_calls[0]
        assert secret_token not in cmd
        assert secret_user not in cmd
        assert secret_token not in json.dumps(env or {})
        assert secret_user not in json.dumps(env or {})

        # Absent from logs
        all_logs = "\n".join(rec.getMessage() for rec in caplog.records)
        assert secret_token not in all_logs
        assert secret_user not in all_logs

        # Absent from every persisted DB field including alk_inspection
        row.refresh_from_db()
        persisted = json.dumps(
            {
                "name": row.name,
                "image_ref": row.image_ref,
                "probe_source": row.probe_source,
                "resolved_image_digest": row.resolved_image_digest,
                "tables": row.tables,
                "tools": row.tools,
                "personal_data": row.personal_data,
                "relationships": row.relationships,
                "stages": row.stages,
                "not_read": row.not_read,
                "schema_sql": row.schema_sql,
                "alk_inspection": row.alk_inspection,
            }
        )
        assert secret_token not in persisted
        assert secret_user not in persisted

    def test_registry_token_redacted_on_crash_and_structured_error(
        self, sandbox_env, caplog
    ):
        secret_user = "bot-user-99"
        secret_token = "ghp_LEAKED_IN_STDERR_SECRET_12345"
        caplog.set_level(logging.WARNING, logger=harness_image_world_sandbox.__name__)

        crash_sbx = _FakeSandbox(
            exit_code=2,
            response_body=None,
            stderr=f"fatal error auth={secret_user}:{secret_token}",
        )
        err_sbx = _FakeSandbox(
            exit_code=1,
            response_body=_envelope_error(
                "inspect",
                code="private_registry_auth_required",
                message=f"denied for {secret_user} token={secret_token}",
                stage="verify_access",
            ),
        )
        sandbox_env(crash_sbx, err_sbx)

        with pytest.raises(HostedHarnessError) as crash_exc:
            inspect_in_sandbox(
                PINNED_GHCR,
                "sqlite_mcp",
                registry_auth={"username": secret_user, "token": secret_token},
            )
        assert crash_exc.value.status_code == 502
        assert crash_exc.value.code == "container_image_inspector_failed"
        assert secret_token not in crash_exc.value.message
        assert crash_sbx.deleted

        with pytest.raises(HostedHarnessError) as auth_exc:
            inspect_in_sandbox(
                PINNED_GHCR,
                "sqlite_mcp",
                registry_auth={"username": secret_user, "token": secret_token},
            )
        assert auth_exc.value.status_code == 422
        assert auth_exc.value.code == "private_registry_auth_required"
        assert secret_token not in auth_exc.value.message
        assert secret_token not in json.dumps(auth_exc.value.details or {})
        assert err_sbx.deleted

        logged = "\n".join(rec.getMessage() for rec in caplog.records)
        assert secret_token not in logged
        assert secret_user not in logged
        _assert_all_slots_released()


class TestErrorMappingAndCleanup:
    @pytest.mark.parametrize("exit_code", [124, 137])
    def test_timeout_exit_codes_map_to_504_retryable_and_cleanup(
        self, sandbox_env, exit_code
    ):
        sbx = _FakeSandbox(exit_code=exit_code, response_body=None, stderr="timed out")
        sandbox_env(sbx)

        with pytest.raises(HostedHarnessError) as exc:
            inspect_in_sandbox(PINNED_GHCR, "sqlite_mcp")

        assert exc.value.status_code == 504
        assert exc.value.code == "inspection_timeout"
        assert exc.value.retryable is True
        assert exc.value.details["failed_stage"] == "inspect_schema"
        assert sbx.reads == []
        assert sbx.deleted
        _assert_all_slots_released()

    def test_provider_timeout_maps_to_504_retryable_for_validate_staged(
        self, sandbox_env
    ):
        sbx = _FakeSandbox(
            exec_error=SandboxProviderError("request timed out", status_code=408)
        )
        sandbox_env(sbx)
        staged = json.dumps(_oci_inspection_dict()).encode("utf-8")

        with pytest.raises(HostedHarnessError) as exc:
            validate_staged_in_sandbox(
                staged, image_ref=PINNED_GHCR, runtime="sqlite_mcp"
            )

        assert exc.value.status_code == 504
        assert exc.value.retryable is True
        assert sbx.deleted
        _assert_all_slots_released()

    def test_missing_response_file_maps_to_503_unavailable(self, sandbox_env):
        inspect_sbx = _FakeSandbox(
            exit_code=1,
            response_body=None,
            stderr="No module named fi.alk.harness.container_image.__main__",
        )
        validate_sbx = _FakeSandbox(
            exit_code=1,
            response_body=None,
            stderr="No module named fi.alk.harness.container_image.__main__",
        )
        sandbox_env(inspect_sbx, validate_sbx)

        with pytest.raises(HostedHarnessError) as exc:
            inspect_in_sandbox(PINNED_GHCR, "sqlite_mcp")
        assert exc.value.status_code == 503
        assert exc.value.code == "container_image_inspector_unavailable"
        assert inspect_sbx.deleted

        staged = json.dumps(_oci_inspection_dict()).encode("utf-8")
        with pytest.raises(HostedHarnessError) as val_exc:
            validate_staged_in_sandbox(
                staged, image_ref=PINNED_GHCR, runtime="sqlite_mcp"
            )
        assert val_exc.value.status_code == 503
        assert val_exc.value.code == "container_image_builder_unavailable"
        assert validate_sbx.deleted
        _assert_all_slots_released()

    @pytest.mark.parametrize(
        ("exit_code", "body"),
        [
            (2, None),
            (139, None),
            (0, b""),
            (0, b"not-json{"),
            (
                0,
                json.dumps(
                    {
                        "version": "wrong.v0",
                        "operation": "inspect",
                        "ok": True,
                        "result": {},
                    }
                ).encode(),
            ),
            (
                0,
                json.dumps(
                    {
                        "version": RESPONSE_VERSION,
                        "operation": "validate_staged",
                        "ok": True,
                        "result": {},
                    }
                ).encode(),
            ),
            (
                1,
                json.dumps(
                    {
                        "version": RESPONSE_VERSION,
                        "operation": "inspect",
                        "ok": True,
                        "result": {},
                    }
                ).encode(),
            ),
            (0, Oversized(4096)),
        ],
    )
    def test_crash_or_invalid_envelope_maps_to_502_and_cleans_up(
        self, sandbox_env, monkeypatch, exit_code, body
    ):
        monkeypatch.setattr(harness_image_world_sandbox, "MAX_RESPONSE_BYTES", 1024)
        sbx = _FakeSandbox(exit_code=exit_code, response_body=body, stderr="boom")
        sandbox_env(sbx)

        with pytest.raises(HostedHarnessError) as exc:
            inspect_in_sandbox(PINNED_GHCR, "sqlite_mcp")

        assert exc.value.status_code == 502
        assert exc.value.code == "container_image_inspector_failed"
        assert sbx.deleted
        _assert_all_slots_released()

    def test_sandbox_capacity_exhausted_maps_to_429_retryable(
        self, sandbox_env, monkeypatch
    ):
        monkeypatch.setattr(
            helper_sandbox, "acquire_platform_slot", lambda *_a, **_kw: None
        )
        sandbox_env()

        with pytest.raises(HostedHarnessError) as exc:
            inspect_in_sandbox(PINNED_GHCR, "sqlite_mcp")

        assert exc.value.status_code == 429
        assert exc.value.code == "sandbox_capacity_full"
        assert exc.value.retryable is True
        _assert_all_slots_released()

    def test_provider_capacity_error_maps_to_429_retryable(self, sandbox_env):
        sandbox_env(
            *[
                SandboxCapacityError("rate limited", retry_after_seconds=1.0)
                for _ in range(6)
            ]
        )

        with pytest.raises(HostedHarnessError) as exc:
            inspect_in_sandbox(PINNED_GHCR, "sqlite_mcp")

        assert exc.value.status_code == 429
        assert exc.value.code == "sandbox_capacity_full"
        assert exc.value.retryable is True
        _assert_all_slots_released()

    def test_provider_config_error_maps_to_503(self, sandbox_env, monkeypatch):
        sandbox_env()
        monkeypatch.setattr(
            harness_image_world_sandbox,
            "get_sandbox_provider",
            lambda: (_ for _ in ()).throw(
                SandboxProviderConfigurationError("missing E2B key")
            ),
        )

        with pytest.raises(HostedHarnessError) as exc:
            inspect_in_sandbox(PINNED_GHCR, "sqlite_mcp")

        assert exc.value.status_code == 503
        assert exc.value.code == "container_image_inspector_unavailable"
        assert exc.value.retryable is False

    @pytest.mark.parametrize(
        ("alk_code", "stage", "expected_status", "expected_stage", "extra"),
        [
            (
                "private_registry_auth_required",
                "verify_access",
                422,
                "verify_access",
                {"needs_registry_auth": True},
            ),
            (
                "runtime_unsupported",
                "detect_runtime",
                400,
                "detect_runtime",
                {"supported_runtimes": list(SUPPORTED_RUNTIMES)},
            ),
            (
                "container_world_empty",
                "inspect_schema",
                409,
                "inspect_schema",
                {},
            ),
            (
                "network_refused",
                "inspect_schema",
                422,
                "inspect_schema",
                {},
            ),
            (
                "container_image_invalid",
                "inspect_schema",
                422,
                "inspect_schema",
                {},
            ),
            (
                "unsupported_layer_compression",
                "inspect_schema",
                422,
                "inspect_schema",
                {},
            ),
        ],
    )
    def test_structured_alk_errors_route_through_map_container_image_error(
        self, sandbox_env, alk_code, stage, expected_status, expected_stage, extra
    ):
        sbx = _FakeSandbox(
            exit_code=1,
            response_body=_envelope_error(
                "inspect",
                code=alk_code,
                message="structured failure",
                stage=stage,
            ),
        )
        sandbox_env(sbx)

        with pytest.raises(HostedHarnessError) as exc:
            inspect_in_sandbox(PINNED_GHCR, "sqlite_mcp")

        assert exc.value.status_code == expected_status
        assert exc.value.code == alk_code
        assert exc.value.details["failed_stage"] == expected_stage
        for key, value in extra.items():
            assert exc.value.details[key] == value
        if alk_code == "unsupported_layer_compression":
            assert "zstd" in exc.value.message.lower()
            assert "gzip" in exc.value.message.lower()
        elif alk_code == "container_image_invalid":
            assert "invalid" in exc.value.message.lower()
        assert sbx.deleted
        _assert_all_slots_released()

    def test_cli_invalid_request_error_maps_to_502_not_422(self, sandbox_env):
        sbx = _FakeSandbox(
            exit_code=1,
            response_body=_envelope_error(
                "inspect",
                code="invalid_request",
                message="unknown field in request",
                stage="resolve_digest",
            ),
        )
        sandbox_env(sbx)

        with pytest.raises(HostedHarnessError) as exc:
            inspect_in_sandbox(PINNED_GHCR, "sqlite_mcp")

        assert exc.value.status_code == 502
        assert exc.value.code == "container_image_inspector_failed"
        assert sbx.deleted
        _assert_all_slots_released()

    @pytest.mark.parametrize("bad_executor", ["bogus", "", "docker"])
    def test_invalid_executor_setting_fails_loud_with_503(self, settings, bad_executor):
        settings.HARNESS_CONTAINER_IMAGE_EXECUTOR = bad_executor

        with pytest.raises(HostedHarnessError) as inspect_exc:
            harness_image_worlds._alk_inspect(PINNED_GHCR, "sqlite_mcp")
        assert inspect_exc.value.status_code == 503
        assert inspect_exc.value.code == "container_image_inspector_unavailable"

        staged = json.dumps(_oci_inspection_dict()).encode("utf-8")
        with pytest.raises(HostedHarnessError) as val_exc:
            harness_image_worlds._validate_staged_inspection_schema(
                staged, image_ref=PINNED_GHCR, runtime="sqlite_mcp"
            )
        assert val_exc.value.status_code == 503
        assert val_exc.value.code == "container_image_builder_unavailable"


class TestPerRegistryEgressAllowlists:
    def test_docker_hub_allowlist(self, settings):
        settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS = ()
        for ref in (
            "python:3.12-slim",
            "library/python:3.12-slim",
            f"docker.io/library/python@{DIGEST_A}",
            "index.docker.io/myorg/app:v1",
        ):
            domains = set(egress_domains_for_image(ref))
            assert {
                "registry-1.docker.io",
                "auth.docker.io",
                "production.cloudflare.docker.com",
                "docker-images-prod.6aa30f8b08e16409b46e0173d6de2f56.r2.cloudflarestorage.com",
                "*.docker.io",
                "*.docker.com",
            }.issubset(domains)
            assert "ghcr.io" not in domains

    def test_ghcr_allowlist(self, settings):
        settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS = ()
        domains = set(egress_domains_for_image(PINNED_GHCR))
        assert domains == {
            "ghcr.io",
            "pkg-containers.githubusercontent.com",
            "objects.githubusercontent.com",
        }

    def test_gcr_and_artifact_registry_allowlist(self, settings):
        settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS = ()
        ar_host = "us-central1-docker.pkg.dev"
        domains = set(egress_domains_for_image(f"{ar_host}/proj/repo/app@{DIGEST_A}"))
        assert domains == {
            ar_host,
            "gcr.io",
            "*.gcr.io",
            "*.pkg.dev",
            "storage.googleapis.com",
        }

    def test_quay_allowlist(self, settings):
        settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS = ()
        domains = set(egress_domains_for_image(f"quay.io/acme/app@{DIGEST_A}"))
        assert domains == {
            "quay.io",
            "cdn.quay.io",
            "cdn01.quay.io",
            "cdn02.quay.io",
            "cdn03.quay.io",
            "*.amazonaws.com",
        }

    def test_ecr_allowlist_has_no_middle_wildcards(self, settings):
        settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS = ()
        assert all(
            "*" not in (domain[2:] if domain.startswith("*.") else domain)
            for domain in _ECR_EGRESS_DOMAINS
        )
        ecr_host = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
        domains = set(egress_domains_for_image(f"{ecr_host}/team/app@{DIGEST_A}"))
        assert domains == {
            ecr_host,
            "public.ecr.aws",
            "*.amazonaws.com",
        }

    @pytest.mark.parametrize(
        "image_ref",
        [
            "python:3.12-slim",
            f"docker.io/library/python@{DIGEST_A}",
            PINNED_GHCR,
            f"gcr.io/proj/app@{DIGEST_A}",
            f"us-central1-docker.pkg.dev/proj/repo/app@{DIGEST_A}",
            f"quay.io/acme/app@{DIGEST_A}",
            f"public.ecr.aws/org/app@{DIGEST_A}",
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/team/app@{DIGEST_A}",
            f"registry.acme.example/team/app@{DIGEST_A}",
        ],
    )
    def test_every_registry_allowlist_passes_resolved_egress_validation(
        self, settings, image_ref
    ):
        settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS = ()
        domains = egress_domains_for_image(image_ref)
        _validate_resolved_egress_domains(domains, max_domains=None)

    def test_extra_domains_merged_and_invalid_or_private_rejected(
        self, settings, sandbox_env
    ):
        settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS = (
            "cdn.custom.example",
            "*.mirror.example",
        )
        domains = set(egress_domains_for_image("registry.acme.example/team/app:v1"))
        assert domains == {
            "registry.acme.example",
            "cdn.custom.example",
            "*.mirror.example",
        }

        # validate_staged ignores extra inspect egress domains and keeps zero egress!
        sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok("validate_staged", {"fingerprint": FINGERPRINT}),
        )
        provider = sandbox_env(sbx)
        settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS = (
            "cdn.custom.example",
        )
        validate_staged_in_sandbox(
            json.dumps(_oci_inspection_dict()).encode("utf-8"),
            image_ref=PINNED_GHCR,
            runtime="sqlite_mcp",
        )
        assert provider.specs[0].allowed_domains == ()
        assert provider.specs[0].unrestricted_egress is False

        # Private/loopback or invalid middle-wildcard extra domains are refused fail-closed
        for bad_domain in ("localhost", "*.dkr.ecr.*.amazonaws.com"):
            settings.HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS = (bad_domain,)
            with pytest.raises(HostedHarnessError) as exc:
                egress_domains_for_image(PINNED_GHCR)
            assert exc.value.status_code == 503
            assert exc.value.code == "container_image_inspector_unavailable"


class TestTamperedResultGuard:
    @pytest.mark.parametrize(
        ("requested", "returned_ref", "returned_resolved"),
        [
            ("nginx:alpine", f"nginx@{DIGEST_A}", f"nginx@{DIGEST_A}"),
            (
                f"docker.io/library/nginx@{DIGEST_A}",
                f"nginx@{DIGEST_A}",
                f"docker.io/library/nginx@{DIGEST_A}",
            ),
            (
                "library/nginx:1.27",
                f"docker.io/library/nginx@{DIGEST_A}",
                DIGEST_A,
            ),
        ],
    )
    def test_docker_hub_library_short_form_accepted(
        self, sandbox_env, requested, returned_ref, returned_resolved
    ):
        sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok(
                "inspect",
                _oci_inspection_dict(
                    image_ref=returned_ref,
                    resolved_image_digest=returned_resolved,
                ),
            ),
        )
        sandbox_env(sbx)

        result = inspect_in_sandbox(requested, "sqlite_mcp")
        assert result["image_ref"] == returned_ref
        assert sbx.deleted

    @pytest.mark.parametrize(
        ("requested", "returned_ref", "returned_resolved"),
        [
            # Wrong repository on Docker Hub
            ("nginx:alpine", f"evil/nginx@{DIGEST_A}", f"evil/nginx@{DIGEST_A}"),
            # Wrong repository on GHCR
            (
                PINNED_GHCR,
                f"ghcr.io/evil/billing-world@{DIGEST_A}",
                f"ghcr.io/evil/billing-world@{DIGEST_A}",
            ),
            # Wrong pinned digest
            (
                PINNED_GHCR,
                f"ghcr.io/acme/billing-world@{DIGEST_B}",
                f"ghcr.io/acme/billing-world@{DIGEST_B}",
            ),
            # Mismatched resolved_image_digest digest
            (
                PINNED_GHCR,
                PINNED_GHCR,
                f"ghcr.io/acme/billing-world@{DIGEST_B}",
            ),
            # Mismatched resolved_image_digest repository
            (
                PINNED_GHCR,
                PINNED_GHCR,
                f"ghcr.io/evil/other@{DIGEST_A}",
            ),
            # Unpinned returned image_ref
            ("nginx:alpine", "nginx:alpine", ""),
        ],
    )
    def test_mismatched_repository_or_digest_rejected_with_502(
        self, sandbox_env, requested, returned_ref, returned_resolved
    ):
        sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok(
                "inspect",
                _oci_inspection_dict(
                    image_ref=returned_ref,
                    resolved_image_digest=returned_resolved,
                ),
            ),
        )
        sandbox_env(sbx)

        with pytest.raises(HostedHarnessError) as exc:
            inspect_in_sandbox(requested, "sqlite_mcp")

        assert exc.value.status_code == 502
        assert exc.value.code == "container_image_inspector_failed"
        assert sbx.deleted
        _assert_all_slots_released()

    @pytest.mark.parametrize("bad_probe_source", ["fixture", "", None, "synthetic"])
    def test_untrusted_or_missing_probe_source_rejected_with_502(
        self, sandbox_env, bad_probe_source
    ):
        payload = _oci_inspection_dict()
        if bad_probe_source is None:
            payload.pop("probe_source", None)
        else:
            payload["probe_source"] = bad_probe_source
        sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok("inspect", payload),
        )
        sandbox_env(sbx)

        with pytest.raises(HostedHarnessError) as exc:
            inspect_in_sandbox(PINNED_GHCR, "sqlite_mcp")

        assert exc.value.status_code == 502
        assert exc.value.code == "container_image_inspector_failed"
        assert sbx.deleted
        _assert_all_slots_released()


class TestClaimConcurrentRowChange:
    def test_claim_runs_validation_outside_atomic_block_and_detects_concurrent_edit(
        self, organization, workspace, user, sandbox_env
    ):
        from django.db import connection

        inspect_sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok("inspect", _oci_inspection_dict()),
        )

        observed_savepoint_depths: list[int] = []
        row_holder: list[HarnessImageWorldInspection] = []

        def mutate_row_during_validation(_sbx, _cmd, _env, _timeout):
            # Validation runs inside the sandbox, strictly outside the DB row lock!
            observed_savepoint_depths.append(len(connection.savepoint_ids))
            target = row_holder[0]
            # Simulate a concurrent PII action update while the sandbox validates
            review_image_world(
                target,
                section="personal_data",
                approved=True,
                personal_data_actions={"customers.email": "drop_column"},
            )

        validate_sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok("validate_staged", {"fingerprint": FINGERPRINT}),
            on_exec=mutate_row_during_validation,
        )
        sandbox_env(inspect_sbx, validate_sbx)

        row = inspect_image_world(
            organization,
            workspace,
            user,
            image_ref=PINNED_GHCR,
            runtime="sqlite_mcp",
        )
        for section in REVIEW_SECTIONS:
            row = review_image_world(row, section=section, approved=True)
        row_holder.append(row)
        baseline_depth = len(connection.savepoint_ids)

        with pytest.raises(HostedHarnessError) as exc:
            claim_image_world_build(row)

        assert exc.value.status_code == 409
        assert exc.value.code == "inspection_changed"
        assert observed_savepoint_depths == [baseline_depth]
        row.refresh_from_db()
        assert row.status == HarnessImageWorldInspection.Status.INSPECTED
        assert validate_sbx.deleted
        _assert_all_slots_released()

    def test_concurrent_second_click_while_building_unbound_is_idempotent(
        self, organization, workspace, user, sandbox_env
    ):
        inspect_sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok("inspect", _oci_inspection_dict()),
        )

        row_holder: list[HarnessImageWorldInspection] = []
        first_claim_result: list[Any] = []

        def first_caller_claims_building_while_second_validates(
            _sbx, _cmd, _env, _timeout
        ):
            # Simulate a concurrent first click transitioning status -> BUILDING
            # (still unbound, design_job=None) with identical staged inspection bytes.
            target = row_holder[0]
            target.status = HarnessImageWorldInspection.Status.BUILDING
            target.save(update_fields=["status", "updated_at"])
            first_claim_result.append(target.status)

        validate_sbx = _FakeSandbox(
            exit_code=0,
            response_body=_envelope_ok("validate_staged", {"fingerprint": FINGERPRINT}),
            on_exec=first_caller_claims_building_while_second_validates,
        )
        sandbox_env(inspect_sbx, validate_sbx)

        row = inspect_image_world(
            organization,
            workspace,
            user,
            image_ref=PINNED_GHCR,
            runtime="sqlite_mcp",
        )
        for section in REVIEW_SECTIONS:
            row = review_image_world(row, section=section, approved=True)
        row_holder.append(row)

        expected_sha = hashlib.sha256(staged_inspection_bytes(row)).hexdigest()
        build = claim_image_world_build(row)

        assert first_claim_result == [HarnessImageWorldInspection.Status.BUILDING]
        assert build.existing_job is None
        assert build.payload is not None
        assert (
            build.idempotency_key
            == f"image-world-build:{row.id}:{expected_sha[:32]}:first"
        )
        row.refresh_from_db()
        assert row.status == HarnessImageWorldInspection.Status.BUILDING
        assert validate_sbx.deleted
        _assert_all_slots_released()
