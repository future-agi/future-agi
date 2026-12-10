"""Unit tests for resumable multi-step environment builds, input validation,
new AgentVersion creation on resume, and code-side failure diagnosis."""

from __future__ import annotations

import io
import json
import tarfile
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.models import HostedHarnessJob
from simulate.services.harness_build_checkpoint import (
    AWAITING_USER_INPUT_STAGE,
    BUILD_CHECKPOINT_KEY,
    BUILD_USER_INPUTS_KEY,
    build_input_request_of,
    build_parked,
    completed_stages_for_resume,
    diagnose_build_failure,
    infer_resume_stage,
    input_request_from_refusal,
    inspect_checkpoint_artifacts,
    read_input_needed,
    restorable_build_checkpoint,
    sanitize_input_request,
)
from simulate.services.harness_build_inputs import validate_and_apply_build_inputs
from simulate.services.harness_build_retry import resume_point, retryable
from simulate.services.harness_credential_probes import ProbeResult
from simulate.services.harness_credentials import AGENT_VERSION_KEY_PREFIX
from simulate.services.hosted_harness import HostedHarnessError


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
    state: str = HostedHarnessJob.State.PARKED,
    stage: str = AWAITING_USER_INPUT_STAGE,
    payload: dict | None = None,
    environment_id=None,
    agent_version_id=None,
    agent_version=None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        organization=SimpleNamespace(id=uuid.uuid4()),
        workspace_id=uuid.uuid4(),
        workspace=SimpleNamespace(pk=uuid.uuid4()),
        environment_id=environment_id,
        agent_version_id=agent_version_id,
        agent_version=agent_version,
        state=state,
        current_stage=stage,
        current_attempt_number=1,
        cancel_reason=None,
        cancel_requested_at=None,
        deleted=False,
        failure=None,
        payload=payload or {"agent": {"connector": "http", "config": {}, "secret_refs": {}}, "metadata": {}},
    )


class TestCheckpointInspectionAndRestore:
    def test_infer_resume_stage_follows_verified_artifacts_and_clamps(self):
        empty = _make_tar_gz({})
        assert infer_resume_stage(empty) == "start"
        assert infer_resume_stage(empty, requested_stage="validation") == "start"

        contract_only = _make_tar_gz({"./contract.json": '{"agent_name":"a"}'})
        assert infer_resume_stage(contract_only) == "world"
        assert infer_resume_stage(contract_only, requested_stage="validation") == "world"

        with_world = _make_tar_gz(
            {
                "./contract.json": '{"agent_name":"a"}',
                "./world.sqlite": b"SQLite format 3\x00",
            }
        )
        assert infer_resume_stage(with_world) == "scenarios"
        assert infer_resume_stage(with_world, requested_stage="world") == "world"
        assert infer_resume_stage(with_world, requested_stage="validation") == "scenarios"

        with_scenarios = _make_tar_gz(
            {
                "./contract.json": '{"agent_name":"a"}',
                "./world.sqlite": b"SQLite format 3\x00",
                "./scenarios.json": '[{"scenario_key":"s1"}]',
                "./scenarios/s1/scenario.json": '{"scenario_key":"s1"}',
            }
        )
        assert inspect_checkpoint_artifacts(with_scenarios) == {
            "has_contract": True,
            "has_world": True,
            "has_scenarios": True,
        }
        assert infer_resume_stage(with_scenarios) == "validation"
        assert infer_resume_stage(with_scenarios, requested_stage="checks") == "checks"
        assert infer_resume_stage(with_scenarios, requested_stage="scenarios") == "scenarios"
        assert completed_stages_for_resume("validation") == [
            "understand",
            "world",
            "scenarios",
        ]

    def test_restorable_checkpoint_strips_transient_and_finished_markers(self):
        archive = _make_tar_gz(
            {
                "./contract.json": '{"ok":true}',
                "./world.sqlite": b"db",
                "./scenarios.json": "[]",
                "./cost.json": '{"usd":1.5}',
                "./failure.json": '{"code":"bad"}',
                "./.futureagi-input-needed.json": '{"reason_code":"x"}',
                "./.futureagi-build-finished.json": '{"done":true}',
                "./runtime-validation.json": '{"ok":false}',
                "./generic-harness/certification.json": "{}",
                "./generic-harness/certified-bundle/manifest.json": "{}",
            }
        )
        for_scenarios = _tar_members(restorable_build_checkpoint(archive, "scenarios"))
        assert for_scenarios == {"contract.json", "world.sqlite", "scenarios.json"}

        for_validation = _tar_members(restorable_build_checkpoint(archive, "validation"))
        assert "contract.json" in for_validation
        assert ".futureagi-build-finished.json" in for_validation
        assert "cost.json" not in for_validation
        assert "failure.json" not in for_validation
        assert ".futureagi-input-needed.json" not in for_validation
        assert "runtime-validation.json" not in for_validation
        assert "generic-harness/certification.json" not in for_validation
        assert "generic-harness/certified-bundle/manifest.json" not in for_validation

    def test_read_input_needed_validates_and_sanitizes(self):
        payload = {
            "schema_version": "futureagi.build-input-request.v1",
            "reason_code": "target_runtime_configuration_missing",
            "failed_stage": "validating_environment",
            "resume_stage": "validation",
            "summary": "Missing STRIPE_API_KEY",
            "fields": [
                {
                    "key": "STRIPE_API_KEY",
                    "kind": "secret",
                    "label": "STRIPE_API_KEY",
                    "required": True,
                    "sensitive": True,
                    "process": "agent",
                    "source_location": "runtime.required_environment.agent",
                }
            ],
        }
        sandbox = SimpleNamespace(
            fs=SimpleNamespace(
                download_file=lambda path, _t: json.dumps(payload).encode("utf-8")
                if path == "/work/authoring/.futureagi-input-needed.json"
                else (_ for _ in ()).throw(FileNotFoundError())
            )
        )
        parsed = read_input_needed(sandbox)
        assert parsed is not None
        assert parsed["reason_code"] == "target_runtime_configuration_missing"
        assert parsed["resume_stage"] == "validation"
        assert parsed["fields"][0]["key"] == "STRIPE_API_KEY"

        assert sanitize_input_request({"summary": ""}) is None
        refusal = input_request_from_refusal("phone_number_invalid", "bad number")
        assert refusal is not None
        assert refusal["fields"][0]["key"] == "phone_number"


class TestAgentCodeFailureDiagnosis:
    def test_diagnoses_user_python_import_error_and_strips_internal_paths(self):
        summary = diagnose_build_failure(
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "agent_exited_before_ready",
                "message": "Runtime validation failed",
                "details": {
                    "process_logs": (
                        'Traceback (most recent call last):\n'
                        '  File "/work/source/agent/app.py", line 14, in <module>\n'
                        "ModuleNotFoundError: No module named 'stripe'\n"
                    )
                },
            }
        )
        assert summary is not None
        assert summary["owner"] == "agent_code"
        assert "crashed during startup" in summary["title"].lower()
        assert "missing a Python dependency" in summary["message"]
        assert "agent/app.py" in summary["evidence_excerpt"]
        assert "/work/source/" not in summary["evidence_excerpt"]
        assert "ModuleNotFoundError: No module named 'stripe'" in summary["evidence_excerpt"]
        assert "push a fix" in summary["action_hint"].lower()

    def test_diagnoses_syntax_error_without_closed_cause_and_redacts_secrets(self):
        summary = diagnose_build_failure(
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "message": "SyntaxError: invalid syntax near sk-secret1234567890abcd",
                "details": {},
            }
        )
        assert summary is not None
        assert summary["owner"] == "agent_code"
        assert "syntax error" in summary["message"].lower()
        assert "sk-secret1234567890abcd" not in (summary["evidence_excerpt"] or "")
        assert "[redacted]" in (summary["evidence_excerpt"] or "")

    def test_diagnoses_infrastructure_separately_from_agent_code(self):
        summary = diagnose_build_failure(
            {
                "domain": "infrastructure",
                "stage": "running",
                "code": "sandbox_unreachable",
                "message": "sandbox unreachable",
            }
        )
        assert summary is not None
        assert summary["owner"] == "infrastructure"
        assert "resume from the last completed step" in summary["action_hint"].lower()


class TestBuildResumePointAndRetryable:
    def test_resume_point_supports_all_five_stages(self):
        base = _stub_job(
            state=HostedHarnessJob.State.PARKED,
            stage=AWAITING_USER_INPUT_STAGE,
            payload={
                "metadata": {
                    BUILD_CHECKPOINT_KEY: {
                        "object_key": "harness-build-checkpoints/org/job/abc.tar.gz",
                        "resume_stage": "validation",
                        "input_request": {
                            "reason_code": "target_runtime_configuration_missing",
                            "summary": "Need STRIPE_API_KEY",
                            "fields": [],
                        },
                    }
                }
            },
        )
        assert build_parked(base) is True
        assert build_input_request_of(base)["reason_code"] == "target_runtime_configuration_missing"
        assert retryable(base) is True
        assert resume_point(base) == "validation"

        for stage in ("world", "scenarios", "validation", "checks"):
            base.payload["metadata"][BUILD_CHECKPOINT_KEY]["resume_stage"] = stage
            assert resume_point(base) == stage

        base.payload["metadata"]["authoring_object_key"] = "frozen/archive.tar.gz"
        assert resume_point(base) == "checks"


class TestBuildInputValidationAndVersioning:
    def test_rejects_missing_required_and_reserved_env_vars_before_mutation(self):
        job = _stub_job(
            payload={
                "agent": {"connector": "phone", "config": {}, "secret_refs": {}},
                "metadata": {
                    BUILD_CHECKPOINT_KEY: {
                        "object_key": "cp.tar.gz",
                        "resume_stage": "validation",
                        "input_request": {
                            "reason_code": "target_runtime_configuration_missing",
                            "summary": "Missing STRIPE_API_KEY",
                            "fields": [
                                {
                                    "key": "STRIPE_API_KEY",
                                    "kind": "secret",
                                    "label": "Stripe API key",
                                    "required": True,
                                    "sensitive": True,
                                }
                            ],
                        },
                    }
                },
            }
        )
        with patch(
            "simulate.services.harness_build_inputs._existing_credential_values",
            return_value={},
        ):
            with pytest.raises(HostedHarnessError) as exc_info:
                validate_and_apply_build_inputs(
                    job,
                    inputs={
                        "secret_values": {"SIMULATOR_OPENAI_API_KEY": "bad"},
                        "agent_config": {"phone_number": "not-e164"},
                    },
                    validate_live=False,
                )
        err = exc_info.value
        assert err.status_code == 422
        assert err.code == "build_input_validation_failed"
        field_errors = err.details["field_errors"]
        assert "SIMULATOR_OPENAI_API_KEY" in field_errors
        assert "STRIPE_API_KEY" in field_errors
        assert "phone_number" in field_errors

    def test_rejects_when_live_credential_probe_fails_without_creating_version(self):
        job = _stub_job(
            agent_version_id=uuid.uuid4(),
            payload={
                "agent": {"connector": "http", "config": {}, "secret_refs": {}},
                "metadata": {
                    BUILD_CHECKPOINT_KEY: {
                        "object_key": "cp.tar.gz",
                        "resume_stage": "validation",
                        "input_request": {
                            "reason_code": "target_runtime_configuration_missing",
                            "summary": "Missing OPENAI_API_KEY",
                            "fields": [
                                {
                                    "key": "OPENAI_API_KEY",
                                    "kind": "secret",
                                    "label": "OpenAI API key",
                                    "required": True,
                                    "sensitive": True,
                                }
                            ],
                        },
                    }
                },
            },
        )
        rejected_probe = ProbeResult(
            provider="openai",
            label="OpenAI",
            aliases=("OPENAI_API_KEY",),
            ok=False,
            message="OpenAI rejected OPENAI_API_KEY (HTTP 401).",
            rejected=True,
            retryable=False,
        )
        with (
            patch(
                "simulate.services.harness_build_inputs._existing_credential_values",
                return_value={},
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[rejected_probe],
            ),
            patch(
                "simulate.services.harness_agent_versions.create_agent_version"
            ) as mock_create,
        ):
            with pytest.raises(HostedHarnessError) as exc_info:
                validate_and_apply_build_inputs(
                    job,
                    inputs={"secret_values": {"OPENAI_API_KEY": "sk-invalid"}},
                    validate_live=True,
                )
        assert exc_info.value.status_code == 422
        assert "OPENAI_API_KEY" in exc_info.value.details["field_errors"]
        assert "sk-invalid" not in json.dumps(exc_info.value.details)
        mock_create.assert_not_called()

    def test_creates_new_agent_version_repins_job_and_never_stores_raw_secrets(self):
        parent_ver_id = uuid.uuid4()
        new_ver_id = uuid.uuid4()
        definition = SimpleNamespace(id=uuid.uuid4())
        parent_version = SimpleNamespace(
            id=parent_ver_id,
            agent_definition=definition,
            version_number=1,
        )
        new_version = SimpleNamespace(
            id=new_ver_id,
            agent_definition=definition,
            version_number=2,
        )
        new_runtime = SimpleNamespace(
            id=uuid.uuid4(),
            agent_version=new_version,
            agent_version_id=new_ver_id,
            preflight_status="passed",
            preflight_report={},
        )
        locked_job = _stub_job(
            agent_version_id=parent_ver_id,
            agent_version=parent_version,
            payload={
                "agent": {"connector": "http", "config": {}, "secret_refs": {}},
                "metadata": {
                    BUILD_CHECKPOINT_KEY: {
                        "object_key": "cp.tar.gz",
                        "resume_stage": "validation",
                        "input_request": {
                            "reason_code": "target_runtime_configuration_missing",
                            "summary": "Missing OPENAI_API_KEY",
                            "fields": [
                                {
                                    "key": "OPENAI_API_KEY",
                                    "kind": "secret",
                                    "label": "OpenAI API key",
                                    "required": True,
                                    "sensitive": True,
                                }
                            ],
                        },
                    }
                },
            },
        )
        locked_job.save = MagicMock()

        ok_probe = ProbeResult(
            provider="openai",
            label="OpenAI",
            aliases=("OPENAI_API_KEY",),
            ok=True,
            message="OpenAI accepted OPENAI_API_KEY.",
        )

        mock_qs = MagicMock()
        mock_qs.select_for_update.return_value.select_related.return_value.get.return_value = (
            locked_job
        )

        with (
            patch(
                "simulate.services.harness_build_inputs._existing_credential_values",
                return_value={},
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[ok_probe],
            ),
            patch(
                "simulate.services.harness_build_inputs.transaction.atomic",
            ),
            patch.object(HostedHarnessJob, "no_workspace_objects", mock_qs),
            patch(
                "simulate.services.harness_agent_versions._side_row",
                side_effect=[SimpleNamespace(agent_payload={}), new_runtime],
            ),
            patch(
                "simulate.services.harness_agent_versions.create_agent_version",
                return_value=new_version,
            ) as mock_create,
            patch(
                "simulate.services.harness_design_review.move_build_to"
            ) as mock_move,
        ):
            applied = validate_and_apply_build_inputs(
                locked_job,
                inputs={
                    "secret_values": {"OPENAI_API_KEY": "sk-super-secret-value-123"},
                    "env_values": {"TENANT_REGION": "us-east"},
                    "answers": {"clarification": "Use US pricing"},
                },
                user=SimpleNamespace(pk=1),
                validate_live=True,
            )

        assert applied.new_agent_version_id == str(new_ver_id)
        assert applied.new_agent_version_number == 2
        assert applied.configured_env_names == ("OPENAI_API_KEY", "TENANT_REGION")
        mock_create.assert_called_once()
        mock_move.assert_called_once_with(locked_job, new_runtime)

        # Verify names-only refs in job.payload and ZERO secret values stored anywhere.
        refs = locked_job.payload["agent"]["secret_refs"]
        assert refs["OPENAI_API_KEY"]["key"] == f"{AGENT_VERSION_KEY_PREFIX}OPENAI_API_KEY"
        assert refs["TENANT_REGION"]["key"] == f"{AGENT_VERSION_KEY_PREFIX}TENANT_REGION"
        serialized = json.dumps(locked_job.payload)
        assert "sk-super-secret-value-123" not in serialized
        assert locked_job.payload["metadata"][BUILD_USER_INPUTS_KEY]["answers"] == {
            "clarification": "Use US pricing"
        }
        assert locked_job.payload["metadata"][BUILD_USER_INPUTS_KEY][
            "configured_env_names"
        ] == ["OPENAI_API_KEY", "TENANT_REGION"]


class TestResumeSerializersAndBuildPrompt:
    def test_resume_request_and_response_serializers_accept_all_five_stages(self):
        from simulate.serializers.harness_environment import (
            HarnessEnvironmentBuildResumeRequestSerializer,
            HarnessEnvironmentBuildResumeResponseSerializer,
            HarnessEnvironmentBuildRetrySerializer,
        )

        req = HarnessEnvironmentBuildResumeRequestSerializer(
            data={
                "secret_values": {"OPENAI_API_KEY": "sk-test"},
                "env_values": {"TENANT_REGION": "us"},
                "answers": {"clarification": "Use default flow"},
                "start_over": False,
            }
        )
        assert req.is_valid(), req.errors
        for stage in ("start", "world", "scenarios", "validation", "checks"):
            resp = HarnessEnvironmentBuildResumeResponseSerializer(
                data={
                    "environment_id": str(uuid.uuid4()),
                    "state": "queued",
                    "resume_from": stage,
                    "new_agent_version_id": str(uuid.uuid4()),
                    "new_agent_version_number": 2,
                    "probes": [],
                }
            )
            assert resp.is_valid(), resp.errors
            retry_resp = HarnessEnvironmentBuildRetrySerializer(
                data={
                    "environment_id": str(uuid.uuid4()),
                    "state": "queued",
                    "resume_from": stage,
                }
            )
            assert retry_resp.is_valid(), retry_resp.errors

    def test_ask_harness_to_build_tailors_prompt_for_world_and_scenarios_resume(self):
        from simulate.services.hosted_harness_gateway import _ask_harness_to_build

        job = _stub_job(payload={"metadata": {}})
        job.scenario_count = 4
        attempt = SimpleNamespace(id=uuid.uuid4())
        sent = []
        with patch(
            "simulate.services.hosted_harness_conversation.send_to_harness",
            side_effect=lambda _j, **kw: sent.append(kw["content"]),
        ):
            _ask_harness_to_build(job, attempt, "http://api", resume_stage="world")
            _ask_harness_to_build(job, attempt, "http://api", resume_stage="scenarios")
            _ask_harness_to_build(job, attempt, "http://api", resume_stage=None)

        assert "world stage" in sent[0]
        assert "contract.json" in sent[0]
        assert "scenarios stage" in sent[1]
        assert "contract and world" in sent[1]
        assert sent[2].startswith("Build the test environment")


class TestDevFailureDiagnosticsAndRefusals:
    def test_diagnoses_real_dev_agent_code_failures_cleanly(self):
        from simulate.services.harness_build_checkpoint import diagnose_build_failure

        cases = [
            (
                {
                    "code": "authoring_runtime_validation_failed",
                    "cause": "unknown",
                    "message": (
                        'GeneratedRuntimeError: generated_runtime_secret_material_detected: '
                        '{"files": ["fake_data.py"], "total": 1}'
                    ),
                },
                "agent_code",
                "hardcoded secret",
            ),
            (
                {
                    "code": "authoring_runtime_validation_failed",
                    "cause": "unknown",
                    "message": "BundleAuthorError: runtime_node_package_manager_missing",
                },
                "agent_code",
                "package.json",
            ),
            (
                {
                    "code": "authoring_runtime_validation_failed",
                    "message": (
                        "ProcessRuntimeError: seed/seed_failed (world-db): "
                        'psql:source-schema.sql:57: ERROR: syntax error at or near "AUTOINCREMENT"'
                    ),
                },
                "agent_code",
                "PostgreSQL",
            ),
            (
                {
                    "code": "authoring_runtime_validation_failed",
                    "message": (
                        "anthropic.BadRequestError: Error code: 400 - "
                        "`temperature` is deprecated for this model."
                    ),
                },
                "agent_code",
                "model API call",
            ),
            (
                {
                    "code": "authoring_runtime_validation_failed",
                    "message": (
                        "depends_on/spawn_failed (agent): agent: exited before started_check passed"
                    ),
                },
                "agent_code",
                "exited before becoming ready",
            ),
            (
                {
                    "code": "agent_type_unsupported",
                    "domain": "agent",
                    "message": "Computer-use and crawler agents are not supported yet.",
                },
                "agent_code",
                "not supported yet",
            ),
        ]
        for payload, expected_owner, expected_phrase in cases:
            diag = diagnose_build_failure(payload)
            assert diag is not None
            assert diag["owner"] == expected_owner, (payload, diag)
            assert expected_phrase.lower() in diag["message"].lower(), (payload, diag)

    def test_does_not_misattribute_harness_or_platform_failures_to_agent_code(self):
        from simulate.services.harness_build_checkpoint import diagnose_build_failure

        # ALK invariant review ValueError must stay owner="environment"
        invariant = diagnose_build_failure(
            {
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": "ValueError: Source data invariant review declared no executable check",
            }
        )
        assert invariant["owner"] == "environment"

        # StoreError with incidental port-scan OSError in process logs must stay owner="environment"
        store_err = diagnose_build_failure(
            {
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": "StoreError: no_world_role: a world's SQL runs only with its own roles",
                "details": {
                    "process_logs": "serve error on 8000: OSError(98, 'Address already in use')",
                },
            }
        )
        assert store_err["owner"] == "environment"

        # Platform ingress 502 must stay owner="infrastructure"
        ingress_502 = diagnose_build_failure(
            {
                "code": "spawn_failed",
                "domain": "infrastructure",
                "message": "provider_lifecycle/spawn_failed: platform ingress request was rejected with HTTP 502",
            }
        )
        assert ingress_502["owner"] == "infrastructure"

        # Sandbox timeout must surface resumable timeout message
        timeout = diagnose_build_failure(
            {
                "code": "guest_crashed",
                "domain": "infrastructure",
                "message": "guest entrypoint exited 1",
                "details": {"guest_log_tail": "world saved, reviewing\nthe harness did not finish the build in time"},
            }
        )
        assert timeout["owner"] == "infrastructure"
        assert "timed out" in timeout["title"].lower()
        assert "resume" in timeout["action_hint"].lower()

    def test_provider_credentials_invalid_refusal_builds_livekit_input_request(self):
        from simulate.services.harness_build_checkpoint import input_request_from_refusal

        req = input_request_from_refusal(
            "provider_credentials_invalid",
            "livekit rejected the credentials (HTTP 401) - check the values and run again",
        )
        assert req is not None
        assert req["reason_code"] == "provider_credentials_invalid"
        assert [f["key"] for f in req["fields"]] == [
            "LIVEKIT_URL",
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
        ]


