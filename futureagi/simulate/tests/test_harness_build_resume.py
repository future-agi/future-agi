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
    MAX_BUILD_INPUT_ROUNDS,
    build_input_request_of,
    build_parked,
    completed_stages_for_resume,
    infer_resume_stage,
    input_request_from_refusal,
    inspect_checkpoint_artifacts,
    read_input_needed,
    restorable_build_checkpoint,
    sanitize_input_request,
)
from simulate.services.harness_build_diagnosis import diagnose_build_failure
from simulate.services.harness_build_inputs import (
    _SENSITIVE_FIELD_ERROR,
    _is_sensitive_key,
    probe_build_inputs,
    require_live_preflight_coverage,
    validate_and_apply_build_inputs,
    validate_build_inputs,
)
from simulate.services.harness_build_retry import (
    resume_build_with_inputs,
    resume_point,
    retry_failed_build,
    retryable,
)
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
        schema_version="futureagi.harness-job.v1",
        state=state,
        current_stage=stage,
        current_attempt_number=1,
        cancel_reason=None,
        cancel_requested_at=None,
        deleted=False,
        failure=None,
        payload=payload
        or {
            "agent": {"connector": "http", "config": {}, "secret_refs": {}},
            "metadata": {},
        },
    )


class TestCheckpointInspectionAndRestore:
    def test_infer_resume_stage_follows_verified_artifacts_and_clamps(self):
        empty = _make_tar_gz({})
        assert infer_resume_stage(empty) == "start"
        assert infer_resume_stage(empty, requested_stage="validation") == "start"

        contract_only = _make_tar_gz({"./contract.json": '{"agent_name":"a"}'})
        assert infer_resume_stage(contract_only) == "world"
        assert (
            infer_resume_stage(contract_only, requested_stage="validation") == "world"
        )

        with_world = _make_tar_gz(
            {
                "./contract.json": '{"agent_name":"a"}',
                "./manifest.json": '{"version": 1}',
            }
        )
        assert infer_resume_stage(with_world) == "scenarios"
        assert infer_resume_stage(with_world, requested_stage="world") == "world"
        assert (
            infer_resume_stage(with_world, requested_stage="validation") == "scenarios"
        )

        with_scenarios = _make_tar_gz(
            {
                "./contract.json": '{"agent_name":"a"}',
                "./manifest.json": '{"version": 1}',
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
        assert (
            infer_resume_stage(with_scenarios, requested_stage="checks") == "validation"
        )
        assert (
            infer_resume_stage(with_scenarios, requested_stage="scenarios")
            == "scenarios"
        )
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

        for_validation = _tar_members(
            restorable_build_checkpoint(archive, "validation")
        )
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
                download_file=lambda path, _t: (
                    json.dumps(payload).encode("utf-8")
                    if path == "/work/authoring/.futureagi-input-needed.json"
                    else (_ for _ in ()).throw(FileNotFoundError())
                )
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
                        "Traceback (most recent call last):\n"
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
        assert (
            "ModuleNotFoundError: No module named 'stripe'"
            in summary["evidence_excerpt"]
        )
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
        assert "[REDACTED]" in (summary["evidence_excerpt"] or "")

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
        assert (
            build_input_request_of(base)["reason_code"]
            == "target_runtime_configuration_missing"
        )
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
        mock_qs.select_for_update.return_value.select_related.return_value.get.return_value = locked_job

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
                "simulate.services.harness_agent_versions.version_runtime",
                side_effect=[SimpleNamespace(agent_payload={}), new_runtime],
            ),
            patch(
                "simulate.services.harness_agent_versions.create_agent_version",
                return_value=new_version,
            ) as mock_create,
            patch("simulate.services.harness_design_review.move_build_to") as mock_move,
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
        assert (
            refs["OPENAI_API_KEY"]["key"] == f"{AGENT_VERSION_KEY_PREFIX}OPENAI_API_KEY"
        )
        assert (
            refs["TENANT_REGION"]["key"] == f"{AGENT_VERSION_KEY_PREFIX}TENANT_REGION"
        )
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
                        "GeneratedRuntimeError: generated_runtime_secret_material_detected: "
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
            (
                {
                    "code": "authoring_runtime_validation_failed",
                    "cause": "tool_not_bound",
                    "domain": "environment",
                    "message": (
                        "We couldn't run this agent version in its environment: "
                        "Every tool call stopped before the world ran it."
                    ),
                },
                "agent_code",
                "shape the test world can bind",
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
                "details": {
                    "guest_log_tail": "world saved, reviewing\nthe harness did not finish the build in time"
                },
            }
        )
        assert timeout["owner"] == "infrastructure"
        assert "timed out" in timeout["title"].lower()
        assert "resume" in timeout["action_hint"].lower()

    def test_provider_credentials_invalid_refusal_builds_livekit_input_request(self):
        from simulate.services.harness_build_checkpoint import (
            input_request_from_refusal,
        )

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


class TestSensitiveKeysAndPlaintextGuards:
    @pytest.mark.parametrize(
        "name",
        [
            "max_tokens",
            "min_tokens",
            "token_type",
            "token_limit",
            "auth_method",
            "auth_mode",
            "key_name",
            "key_prefix",
            "pass_threshold",
            "partition_key",
            "private_mode",
            "cert_path",
            "api_url",
            "webhook_url",
            "livekit_url",
            "clarification",
        ],
    )
    def test_non_secret_names_are_not_misclassified_as_sensitive(self, name):
        assert _is_sensitive_key(name) is False

    @pytest.mark.parametrize(
        "name",
        [
            "OPENAI_API_KEY",
            "api_key",
            "apikey",
            "LIVEKIT_API_SECRET",
            "client_secret",
            "password",
            "db_password",
            "db_pass",
            "redis_pwd",
            "passphrase",
            "access_token",
            "github_token",
            "CUA_ENDPOINT_TOKEN",
            "private_key",
            "signing_key",
            "aws_access_key_id",
            "GOOGLE_APPLICATION_CREDENTIALS_JSON",
            "sentry_dsn",
            "connection_string",
            "conn_str",
            "session_cookie",
            "authorization",
            "auth_header",
            "stripe_sk",
        ],
    )
    def test_real_secret_names_are_classified_as_sensitive(self, name):
        assert _is_sensitive_key(name) is True

    def test_non_sensitive_requested_answers_are_accepted_not_dropped(self):
        non_secret_keys = [
            "max_tokens",
            "auth_method",
            "token_type",
            "key_name",
            "pass_threshold",
            "partition_key",
        ]
        job = _stub_job(
            payload={
                "agent": {"connector": "http", "config": {}, "secret_refs": {}},
                "metadata": {
                    BUILD_CHECKPOINT_KEY: {
                        "object_key": "cp.tar.gz",
                        "resume_stage": "validation",
                        "input_request": {
                            "reason_code": "clarification_needed",
                            "summary": "Need config values",
                            "fields": [
                                {
                                    "key": key,
                                    "kind": "text",
                                    "label": key,
                                    "required": True,
                                    "sensitive": False,
                                }
                                for key in non_secret_keys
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
            validated = validate_build_inputs(
                job,
                inputs={
                    "answers": {
                        "max_tokens": "512",
                        "auth_method": "oauth2",
                        "token_type": "jwt",
                        "key_name": "default",
                        "pass_threshold": "0.85",
                        "partition_key": "tenant_id",
                    }
                },
            )
        assert validated.answers == {
            "max_tokens": "512",
            "auth_method": "oauth2",
            "token_type": "jwt",
            "key_name": "default",
            "pass_threshold": "0.85",
            "partition_key": "tenant_id",
        }

    def test_plaintext_buckets_reject_sensitive_and_unrequested_keys_with_422(self):
        job = _stub_job(
            payload={
                "agent": {"connector": "http", "config": {}, "secret_refs": {}},
                "metadata": {
                    BUILD_CHECKPOINT_KEY: {
                        "object_key": "cp.tar.gz",
                        "resume_stage": "validation",
                        "input_request": {
                            "reason_code": "clarification_needed",
                            "summary": "Need settings",
                            "fields": [
                                {
                                    "key": "OPENAI_API_KEY",
                                    "kind": "secret",
                                    "label": "OpenAI key",
                                    "required": False,
                                    "sensitive": True,
                                },
                                {
                                    "key": "client_secret",
                                    "kind": "agent_config",
                                    "label": "Client secret",
                                    "required": False,
                                    "sensitive": False,
                                },
                                {
                                    "key": "max_tokens",
                                    "kind": "agent_config",
                                    "label": "Max tokens",
                                    "required": False,
                                    "sensitive": False,
                                },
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
                validate_build_inputs(
                    job,
                    inputs={
                        "answers": {
                            "OPENAI_API_KEY": "sk-oops",
                            "STRIPE_API_KEY": "sk-unrequested-secret",
                        },
                        "agent_config": {
                            "client_secret": "shh",
                            "unrequested_key": "nope",
                            "max_tokens": 512,
                        },
                    },
                )
        field_errors = exc_info.value.details["field_errors"]
        assert exc_info.value.status_code == 422
        assert field_errors["OPENAI_API_KEY"] == _SENSITIVE_FIELD_ERROR
        assert field_errors["STRIPE_API_KEY"] == _SENSITIVE_FIELD_ERROR
        assert field_errors["client_secret"] == _SENSITIVE_FIELD_ERROR
        assert "not requested" in field_errors["unrequested_key"]
        assert "max_tokens" not in field_errors


class TestPhoneRoutingResumeProbeAndCanonicalPreflight:
    def test_phone_resume_probe_passes_caller_number_and_rejects_disallowed_trunk(self):
        caller = "+14155550199"
        phone_number = "+14155550100"
        job = _stub_job(
            payload={
                "agent": {
                    "connector": "phone",
                    "mode": "connect_only",
                    "config": {
                        "phone_number": "+14155550000",
                        "target_system_prompt": "Help callers.",
                    },
                    "secret_refs": {},
                },
                "metadata": {
                    BUILD_CHECKPOINT_KEY: {
                        "object_key": "cp.tar.gz",
                        "resume_stage": "validation",
                        "input_request": {
                            "reason_code": "phone_number_invalid",
                            "summary": "Provide a valid phone number",
                            "fields": [
                                {
                                    "key": "phone_number",
                                    "kind": "agent_config",
                                    "label": "Phone number",
                                    "required": True,
                                    "sensitive": False,
                                }
                            ],
                        },
                    }
                },
            }
        )
        livekit_secrets = {
            "LIVEKIT_URL": "wss://demo.livekit.cloud",
            "LIVEKIT_API_KEY": "APIdemo",
            "LIVEKIT_API_SECRET": "s" * 32,
            "LIVEKIT_AGENT_NAME": "support-bot",
        }
        rejected_routing = ProbeResult(
            provider="livekit_routing",
            label="LiveKit phone routing",
            aliases=(
                "LIVEKIT_URL",
                "LIVEKIT_API_KEY",
                "LIVEKIT_API_SECRET",
                "LIVEKIT_AGENT_NAME",
            ),
            ok=False,
            message=(
                f"inbound trunk main only accepts calls from its allowed numbers; "
                f"add {caller}, the number we call from"
            ),
        )
        with (
            patch(
                "simulate.services.harness_build_inputs._existing_credential_values",
                return_value=livekit_secrets,
            ),
            patch(
                "simulate.services.phone_telephony.platform_phone_telephony",
                return_value={"SIP_OUTBOUND_FROM_NUMBER": caller},
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[],
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_livekit_phone_routing",
                return_value=rejected_routing,
            ) as mock_routing,
        ):
            validated = validate_build_inputs(
                job, inputs={"agent_config": {"phone_number": phone_number}}
            )
            with pytest.raises(HostedHarnessError) as exc_info:
                probe_build_inputs(validated, validate_live=True)

        mock_routing.assert_called_once()
        called_number, called_values, called_caller = mock_routing.call_args.args
        assert called_number == phone_number
        assert called_caller == caller
        assert called_values["LIVEKIT_AGENT_NAME"] == "support-bot"
        assert exc_info.value.status_code == 422
        assert "phone_number" in exc_info.value.details["field_errors"]
        assert caller in exc_info.value.details["field_errors"]["phone_number"]

    @pytest.mark.django_db
    def test_pass_from_probes_sets_preflighted_at_and_canonical_report_shape(
        self, organization, workspace
    ):
        from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
        from simulate.services.harness_agent_versions import Status, pass_from_probes

        definition = AgentDefinition.objects.create(
            agent_name="Probe Preflight Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=False,
            organization=organization,
            workspace=workspace,
        )
        parent = definition.create_version(
            description="v1", commit_message="v1", status="active"
        )
        parent_rt = HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=parent,
            agent_definition=definition,
            organization=organization,
            workspace=workspace,
            hash="sha256:" + "1" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={"repository": "acme/agent", "ref": "main"},
            trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
            preflight_status=Status.PASSED,
            preflight_report={"source_scan": {"scanned_files": 4}},
        )
        child = definition.create_version(
            description="v2", commit_message="v2", status="draft"
        )
        child_rt = HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=child,
            agent_definition=definition,
            organization=organization,
            workspace=workspace,
            parent=parent_rt,
            hash="sha256:" + "2" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={"repository": "acme/agent", "ref": "main"},
            trigger=HarnessAgentVersionRuntime.Trigger.CREDENTIALS,
            preflight_status=Status.PENDING,
            preflight_report={"reading": {"status": "ready"}},
            preflighted_at=None,
        )

        updated = pass_from_probes(
            child,
            [
                {
                    "provider": "openai",
                    "label": "OpenAI",
                    "aliases": ["OPENAI_API_KEY"],
                    "ok": True,
                    "message": "OpenAI accepted OPENAI_API_KEY (must not be stored).",
                }
            ],
        )

        assert updated is not None
        child_rt.refresh_from_db()
        assert child_rt.preflight_status == Status.PASSED
        assert child_rt.preflighted_at is not None
        report = child_rt.preflight_report
        assert report["reading"] == {"status": "ready"}
        assert report["source_scan"] == {"scanned_files": 4}
        assert report["missing"] == []
        assert report["invalid"] == []
        assert report["unverified"] == []
        assert report["rejected"] == []
        assert report["error"] is None
        assert report["checks"] == [
            {
                "id": "credentials_valid",
                "label": "Credentials validated",
                "status": "passed",
                "missing": [],
            }
        ]
        assert "probes" not in report
        assert "must not be stored" not in json.dumps(report)


class TestLivePreflightCoverageGuard:
    @pytest.mark.parametrize("connector", ["livekit", "phone"])
    def test_refuses_unprobed_secret_on_livekit_and_phone_agents_with_422_up_front(
        self, connector
    ):
        agent_cfg = (
            {"agent_name": "front-desk", "target_system_prompt": "Help callers."}
            if connector == "livekit"
            else {
                "phone_number": "+14155550100",
                "target_system_prompt": "Help callers.",
            }
        )
        job = _stub_job(
            agent_version_id=uuid.uuid4(),
            payload={
                "agent": {
                    "connector": connector,
                    "mode": "connect_only",
                    "config": agent_cfg,
                    "secret_refs": {},
                },
                "metadata": {
                    BUILD_CHECKPOINT_KEY: {
                        "object_key": "cp.tar.gz",
                        "resume_stage": "validation",
                        "input_request": {
                            "reason_code": "target_runtime_configuration_missing",
                            "summary": "Missing CUSTOM_UNPROBED_TOKEN",
                            "fields": [
                                {
                                    "key": "CUSTOM_UNPROBED_TOKEN",
                                    "kind": "secret",
                                    "label": "Custom token",
                                    "required": True,
                                    "sensitive": True,
                                }
                            ],
                        },
                    }
                },
            },
        )
        parent_runtime = SimpleNamespace(
            source_kind=connector,
            source={"provider": connector},
            preflight_status="passed",
        )
        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch("simulate.services.harness_agent_versions.browser_gate"),
            patch(
                "simulate.services.harness_agent_versions.version_runtime",
                return_value=parent_runtime,
            ),
            patch(
                "simulate.services.harness_build_retry.parked_build_attempt_stopping",
                return_value=False,
            ),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_build_inputs._existing_credential_values",
                return_value={},
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[],
            ),
            patch(
                "simulate.services.harness_build_retry._queue_and_start"
            ) as mock_queue_start,
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            resume_build_with_inputs(
                job,
                inputs={"secret_values": {"CUSTOM_UNPROBED_TOKEN": "tok-secret-123"}},
                user=SimpleNamespace(pk=1),
                base_url="https://platform.example",
                validate_live=True,
            )

        err = exc_info.value
        assert err.status_code == 422
        assert err.code == "build_resume_requires_agent_verification"
        assert "Agents page" in err.message
        assert "CUSTOM_UNPROBED_TOKEN" in err.message
        assert err.details["unprobed_fields"] == ["CUSTOM_UNPROBED_TOKEN"]
        assert "Agents page" in err.details["field_errors"]["CUSTOM_UNPROBED_TOKEN"]
        assert "tok-secret-123" not in err.message
        assert "tok-secret-123" not in json.dumps(err.details)
        mock_queue_start.assert_not_called()

    @pytest.mark.parametrize("connector", ["livekit", "phone"])
    def test_refuses_unprobed_agent_config_key_on_livekit_and_phone_agents_with_422(
        self, connector
    ):
        agent_cfg = (
            {"agent_name": "front-desk", "target_system_prompt": "Help callers."}
            if connector == "livekit"
            else {
                "phone_number": "+14155550100",
                "target_system_prompt": "Help callers.",
            }
        )
        job = _stub_job(
            agent_version_id=uuid.uuid4(),
            payload={
                "agent": {
                    "connector": connector,
                    "mode": "connect_only",
                    "config": agent_cfg,
                    "secret_refs": {},
                },
                "metadata": {
                    BUILD_CHECKPOINT_KEY: {
                        "object_key": "cp.tar.gz",
                        "resume_stage": "validation",
                        "input_request": {
                            "reason_code": "clarification_needed",
                            "summary": "Update target system prompt",
                            "fields": [
                                {
                                    "key": "target_system_prompt",
                                    "kind": "agent_config",
                                    "label": "Target system prompt",
                                    "required": True,
                                    "sensitive": False,
                                }
                            ],
                        },
                    }
                },
            },
        )
        parent_runtime = SimpleNamespace(
            source_kind=connector,
            source={"provider": connector},
            preflight_status="passed",
        )
        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch("simulate.services.harness_agent_versions.browser_gate"),
            patch(
                "simulate.services.harness_agent_versions.version_runtime",
                return_value=parent_runtime,
            ),
            patch(
                "simulate.services.harness_build_retry.parked_build_attempt_stopping",
                return_value=False,
            ),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_build_inputs._existing_credential_values",
                return_value={},
            ),
            patch(
                "simulate.services.harness_build_retry._queue_and_start"
            ) as mock_queue_start,
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            resume_build_with_inputs(
                job,
                inputs={
                    "agent_config": {
                        "target_system_prompt": "Answer billing questions concisely."
                    }
                },
                user=SimpleNamespace(pk=1),
                base_url="https://platform.example",
                validate_live=True,
            )

        err = exc_info.value
        assert err.status_code == 422
        assert err.code == "build_resume_requires_agent_verification"
        assert "target_system_prompt" in err.message
        assert "Agents page" in err.message
        assert err.details["unprobed_fields"] == ["target_system_prompt"]
        assert "target_system_prompt" in err.details["field_errors"]
        mock_queue_start.assert_not_called()

    def test_refuses_mixed_probed_and_unprobed_inputs_blaming_only_unprobed_keys(self):
        job = _stub_job(
            agent_version_id=uuid.uuid4(),
            payload={
                "agent": {
                    "connector": "livekit",
                    "mode": "connect_only",
                    "config": {
                        "agent_name": "front-desk",
                        "target_system_prompt": "Help callers.",
                    },
                    "secret_refs": {},
                },
                "metadata": {},
            },
        )
        parent_runtime = SimpleNamespace(
            source_kind="livekit",
            source={"provider": "livekit", "agent_name": "front-desk"},
            preflight_status="passed",
        )
        ok_lk = ProbeResult(
            provider="livekit",
            label="LiveKit",
            aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
            ok=True,
            message="LiveKit accepted credentials.",
        )
        ok_target = ProbeResult(
            provider="livekit_target",
            label="LiveKit agent",
            aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
            ok=True,
            message="LiveKit agent front-desk joined.",
        )
        with (
            patch(
                "simulate.services.harness_build_inputs._existing_credential_values",
                return_value={},
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[ok_lk],
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_provider_target",
                return_value=ok_target,
            ),
        ):
            validated = validate_build_inputs(
                job,
                inputs={
                    "secret_values": {
                        "LIVEKIT_URL": "wss://demo.livekit.cloud",
                        "LIVEKIT_API_KEY": "APIdemo",
                        "LIVEKIT_API_SECRET": "s" * 32,
                        "CUSTOM_UNPROBED_TOKEN": "tok-123",
                    }
                },
            )
            probed = probe_build_inputs(validated, validate_live=True)

        assert probed.fully_probed is False
        assert probed.unprobed_keys == ("CUSTOM_UNPROBED_TOKEN",)
        with pytest.raises(HostedHarnessError) as exc_info:
            require_live_preflight_coverage(job, probed, parent_runtime=parent_runtime)
        err = exc_info.value
        assert err.status_code == 422
        assert err.code == "build_resume_requires_agent_verification"
        assert set(err.details["field_errors"]) == {"CUSTOM_UNPROBED_TOKEN"}
        assert len(err.details["probes"]) == 2

    def test_refuses_retryable_livekit_probe_without_entering_persist_tx(self):
        job = _stub_job(
            agent_version_id=uuid.uuid4(),
            payload={
                "agent": {
                    "connector": "livekit",
                    "mode": "connect_only",
                    "config": {
                        "agent_name": "front-desk",
                        "target_system_prompt": "Help callers.",
                    },
                    "secret_refs": {},
                },
                "metadata": {},
            },
        )
        parent_runtime = SimpleNamespace(
            source_kind="livekit",
            source={"provider": "livekit", "agent_name": "front-desk"},
            preflight_status="passed",
        )
        ok_lk = ProbeResult(
            provider="livekit",
            label="LiveKit",
            aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
            ok=True,
            message="LiveKit accepted credentials.",
        )
        retryable_target = ProbeResult(
            provider="livekit_target",
            label="LiveKit agent",
            aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
            ok=False,
            message="LiveKit server is temporarily unreachable.",
            retryable=True,
        )
        with (
            patch(
                "simulate.services.harness_build_inputs._existing_credential_values",
                return_value={},
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[ok_lk],
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_provider_target",
                return_value=retryable_target,
            ),
        ):
            validated = validate_build_inputs(
                job,
                inputs={
                    "secret_values": {
                        "LIVEKIT_URL": "wss://demo.livekit.cloud",
                        "LIVEKIT_API_KEY": "APIdemo",
                        "LIVEKIT_API_SECRET": "s" * 32,
                    }
                },
            )
            probed = probe_build_inputs(validated, validate_live=True)

        assert probed.fully_probed is False
        assert probed.unprobed_keys == (
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
            "LIVEKIT_URL",
        )
        with pytest.raises(HostedHarnessError) as exc_info:
            require_live_preflight_coverage(job, probed, parent_runtime=parent_runtime)
        err = exc_info.value
        assert err.status_code == 422
        assert err.code == "build_resume_requires_agent_verification"
        assert "Agents page" in err.message
        assert (
            err.details["field_errors"]["LIVEKIT_API_KEY"]
            == "LiveKit server is temporarily unreachable."
        )

    def test_allows_fully_probed_livekit_phone_and_answers_only_resume(self):
        lk_job = _stub_job(
            agent_version_id=uuid.uuid4(),
            payload={
                "agent": {
                    "connector": "livekit",
                    "mode": "connect_only",
                    "config": {
                        "agent_name": "front-desk",
                        "target_system_prompt": "Help callers.",
                    },
                    "secret_refs": {},
                },
                "metadata": {},
            },
        )
        lk_runtime = SimpleNamespace(
            source_kind="livekit",
            source={"provider": "livekit", "agent_name": "front-desk"},
            preflight_status="passed",
        )
        ok_lk = ProbeResult(
            provider="livekit",
            label="LiveKit",
            aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
            ok=True,
            message="LiveKit accepted credentials.",
        )
        ok_target = ProbeResult(
            provider="livekit_target",
            label="LiveKit agent",
            aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
            ok=True,
            message="LiveKit agent front-desk joined.",
        )
        with (
            patch(
                "simulate.services.harness_build_inputs._existing_credential_values",
                return_value={},
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[ok_lk],
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_provider_target",
                return_value=ok_target,
            ),
        ):
            validated = validate_build_inputs(
                lk_job,
                inputs={
                    "secret_values": {
                        "LIVEKIT_URL": "wss://demo.livekit.cloud",
                        "LIVEKIT_API_KEY": "APIdemo",
                        "LIVEKIT_API_SECRET": "s" * 32,
                    }
                },
            )
            probed = probe_build_inputs(validated, validate_live=True)
        assert probed.fully_probed is True
        assert probed.unprobed_keys == ()
        require_live_preflight_coverage(lk_job, probed, parent_runtime=lk_runtime)

        # Answers-only resume on LiveKit creates no new AgentVersion -> allowed.
        with patch(
            "simulate.services.harness_build_inputs._existing_credential_values",
            return_value={},
        ):
            ans_validated = validate_build_inputs(
                lk_job, inputs={"answers": {"clarification": "Use US flow"}}
            )
            ans_probed = probe_build_inputs(ans_validated, validate_live=True)
        require_live_preflight_coverage(lk_job, ans_probed, parent_runtime=lk_runtime)

        # Phone routing fully probed with SIP_OUTBOUND_FROM_NUMBER -> allowed.
        phone_job = _stub_job(
            agent_version_id=uuid.uuid4(),
            payload={
                "agent": {
                    "connector": "phone",
                    "mode": "connect_only",
                    "config": {
                        "phone_number": "+14155550000",
                        "target_system_prompt": "Help callers.",
                    },
                    "secret_refs": {},
                },
                "metadata": {
                    BUILD_CHECKPOINT_KEY: {
                        "object_key": "cp.tar.gz",
                        "resume_stage": "validation",
                        "input_request": {
                            "reason_code": "phone_number_invalid",
                            "summary": "Fix phone number",
                            "fields": [
                                {
                                    "key": "phone_number",
                                    "kind": "agent_config",
                                    "label": "Phone number",
                                    "required": True,
                                    "sensitive": False,
                                }
                            ],
                        },
                    }
                },
            },
        )
        phone_runtime = SimpleNamespace(
            source_kind="phone",
            source={"phone_number": "+14155550000"},
            preflight_status="passed",
        )
        ok_routing = ProbeResult(
            provider="livekit_routing",
            label="LiveKit phone routing",
            aliases=(
                "LIVEKIT_URL",
                "LIVEKIT_API_KEY",
                "LIVEKIT_API_SECRET",
                "LIVEKIT_AGENT_NAME",
            ),
            ok=True,
            message="SIP inbound trunk routes calls cleanly.",
        )
        with (
            patch(
                "simulate.services.harness_build_inputs._existing_credential_values",
                return_value={
                    "LIVEKIT_URL": "wss://demo.livekit.cloud",
                    "LIVEKIT_API_KEY": "APIdemo",
                    "LIVEKIT_API_SECRET": "s" * 32,
                    "LIVEKIT_AGENT_NAME": "support-bot",
                },
            ),
            patch(
                "simulate.services.phone_telephony.platform_phone_telephony",
                return_value={"SIP_OUTBOUND_FROM_NUMBER": "+14155550199"},
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[],
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_livekit_phone_routing",
                return_value=ok_routing,
            ),
        ):
            phone_validated = validate_build_inputs(
                phone_job, inputs={"agent_config": {"phone_number": "+14155550100"}}
            )
            phone_probed = probe_build_inputs(phone_validated, validate_live=True)
        assert phone_probed.fully_probed is True
        assert phone_probed.unprobed_keys == ()
        require_live_preflight_coverage(
            phone_job, phone_probed, parent_runtime=phone_runtime
        )

    @pytest.mark.parametrize(
        ("source_kind", "connector"),
        [
            ("github", "http"),
            ("archive", "http"),
            ("provider", "vapi"),
            ("provider", "retell"),
        ],
    )
    def test_allows_unprobed_secrets_and_config_on_non_livekit_agents(
        self, source_kind, connector
    ):
        job = _stub_job(
            agent_version_id=uuid.uuid4(),
            payload={
                "agent": {"connector": connector, "config": {}, "secret_refs": {}},
                "metadata": {
                    BUILD_CHECKPOINT_KEY: {
                        "object_key": "cp.tar.gz",
                        "resume_stage": "validation",
                        "input_request": {
                            "reason_code": "target_runtime_configuration_missing",
                            "summary": "Missing custom settings",
                            "fields": [
                                {
                                    "key": "MERCHANT_ID",
                                    "kind": "secret",
                                    "label": "Merchant ID",
                                    "required": True,
                                    "sensitive": True,
                                },
                                {
                                    "key": "max_tokens",
                                    "kind": "agent_config",
                                    "label": "Max tokens",
                                    "required": False,
                                    "sensitive": False,
                                },
                            ],
                        },
                    }
                },
            },
        )
        parent_runtime = SimpleNamespace(
            source_kind=source_kind,
            source={"provider": connector} if source_kind == "provider" else {},
            preflight_status="passed",
        )
        with (
            patch(
                "simulate.services.harness_build_inputs._existing_credential_values",
                return_value={},
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[],
            ),
        ):
            validated = validate_build_inputs(
                job,
                inputs={
                    "secret_values": {
                        "MERCHANT_ID": "m-42",
                        "CUSTOM_TOKEN": "tok-abc",
                    },
                    "agent_config": {"max_tokens": 512},
                },
            )
            probed = probe_build_inputs(validated, validate_live=True)

        assert probed.fully_probed is False
        assert probed.unprobed_keys == ("CUSTOM_TOKEN", "MERCHANT_ID", "max_tokens")
        require_live_preflight_coverage(job, probed, parent_runtime=parent_runtime)

    def test_validate_and_apply_also_refuses_unprobed_livekit_before_creating_version(
        self,
    ):
        parent_ver_id = uuid.uuid4()
        definition = SimpleNamespace(id=uuid.uuid4())
        parent_version = SimpleNamespace(
            id=parent_ver_id,
            agent_definition=definition,
            version_number=1,
        )
        parent_runtime = SimpleNamespace(
            source_kind="livekit",
            source={"provider": "livekit", "agent_name": "front-desk"},
            preflight_status="passed",
            agent_payload={},
        )
        locked_job = _stub_job(
            agent_version_id=parent_ver_id,
            agent_version=parent_version,
            payload={
                "agent": {
                    "connector": "livekit",
                    "mode": "connect_only",
                    "config": {
                        "agent_name": "front-desk",
                        "target_system_prompt": "Help callers.",
                    },
                    "secret_refs": {},
                },
                "metadata": {},
            },
        )
        mock_qs = MagicMock()
        mock_qs.select_for_update.return_value.select_related.return_value.get.return_value = locked_job

        with (
            patch(
                "simulate.services.harness_build_inputs._existing_credential_values",
                return_value={},
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[],
            ),
            patch("simulate.services.harness_build_inputs.transaction.atomic"),
            patch.object(HostedHarnessJob, "no_workspace_objects", mock_qs),
            patch(
                "simulate.services.harness_agent_versions.version_runtime",
                return_value=parent_runtime,
            ),
            patch(
                "simulate.services.harness_agent_versions.create_agent_version"
            ) as mock_create,
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            validate_and_apply_build_inputs(
                locked_job,
                inputs={"secret_values": {"CUSTOM_UNPROBED_TOKEN": "tok-123"}},
                user=SimpleNamespace(pk=1),
                validate_live=True,
            )

        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "build_resume_requires_agent_verification"
        mock_create.assert_not_called()


def _create_parked_db_job(
    user,
    workspace,
    *,
    connector="http",
    mode=None,
    agent_config=None,
    agent_version=None,
    checkpoint_key="harness-build-checkpoints/org/job/cp.tar.gz",
    resume_stage="validation",
    rounds=1,
    fields=None,
    state=HostedHarnessJob.State.PARKED,
    current_stage=AWAITING_USER_INPUT_STAGE,
    attempt_number=1,
):
    from simulate.services.hosted_harness import create_hosted_job

    payload = {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "github",
            "repository": "acme/support-agent",
            "ref": "main",
            "visibility": "public",
        },
        "agent": {
            "connector": connector,
            **({"mode": mode} if mode else {}),
            "config": dict(agent_config or {}),
            "secret_refs": {},
        },
        "scenario_count": 3,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 2,
            "memory_mb": 4096,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": 3600,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": [],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "retryable_domains": ["infrastructure"],
        },
        "artifacts": {"level": "traces", "retention_days": 30},
        "metadata": {
            BUILD_CHECKPOINT_KEY: {
                "object_key": checkpoint_key,
                "digest": "sha256:" + "a" * 64,
                "size": 128,
                "saved_at": "2026-12-11T09:00:00+00:00",
                "attempt_number": attempt_number,
                "resume_stage": resume_stage,
                "failed_stage": "validating_environment",
                "completed_stages": ["understand", "world", "scenarios"],
                "rounds": rounds,
                "reason": "needs_input",
                "input_request": {
                    "schema_version": "futureagi.build-input-request.v1",
                    "reason_code": "target_runtime_configuration_missing",
                    "failed_stage": "validating_environment",
                    "resume_stage": resume_stage,
                    "summary": "Missing required input",
                    "fields": fields
                    if fields is not None
                    else [
                        {
                            "key": "OPENAI_API_KEY",
                            "kind": "secret",
                            "label": "OpenAI API key",
                            "description": "",
                            "required": True,
                            "sensitive": True,
                            "process": "agent",
                            "source_location": None,
                            "options": [],
                            "validation": {},
                        }
                    ],
                    "allow_start_over": True,
                    "allow_cancel": True,
                },
            }
        },
    }
    job, _ = create_hosted_job(
        user.organization,
        payload,
        idempotency_key=uuid.uuid4().hex,
        workspace=workspace,
        state=state,
    )
    job.current_stage = current_stage
    job.current_attempt_number = attempt_number
    if agent_version is not None:
        job.agent_version = agent_version
        job.payload["metadata"]["build_agent_version_id"] = str(agent_version.id)
    job.save(
        update_fields=[
            "current_stage",
            "current_attempt_number",
            "agent_version",
            "payload",
        ]
    )
    return job


@pytest.mark.django_db
class TestAtomicResumeTransactionsConflictsAndReverts:
    @pytest.mark.parametrize("connector", ["livekit", "phone"])
    def test_livekit_and_phone_unprobed_secret_refused_with_422_up_front(
        self, user, workspace, connector
    ):
        from simulate.models import (
            AgentDefinition,
            AgentVersion,
            HarnessAgentVersionRuntime,
        )
        from simulate.services.harness_agent_versions import Status

        definition = AgentDefinition.objects.create(
            agent_name=f"{connector.title()} Voice Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            inbound=True,
            organization=user.organization,
            workspace=workspace,
        )
        v1 = definition.create_version(
            description="Help callers.", commit_message="v1", status="active"
        )
        is_livekit = connector == "livekit"
        agent_cfg = (
            {"agent_name": "front-desk", "target_system_prompt": "Help callers."}
            if is_livekit
            else {
                "phone_number": "+14155550100",
                "target_system_prompt": "Help callers.",
            }
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=v1,
            agent_definition=definition,
            organization=user.organization,
            workspace=workspace,
            hash="sha256:" + ("a" if is_livekit else "c") * 64,
            source_kind=(
                HarnessAgentVersionRuntime.SourceKind.LIVEKIT
                if is_livekit
                else HarnessAgentVersionRuntime.SourceKind.PHONE
            ),
            source=(
                {"provider": "livekit", "agent_name": "front-desk"}
                if is_livekit
                else {"phone_number": "+14155550100"}
            ),
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
            preflight_status=Status.PASSED,
            agent_payload={
                "definition_owner": "connected",
                "connector": connector,
                "mode": "connect_only",
                "config": agent_cfg,
            },
        )
        job = _create_parked_db_job(
            user,
            workspace,
            connector=connector,
            mode="connect_only",
            agent_config=agent_cfg,
            agent_version=v1,
            fields=[
                {
                    "key": "CUSTOM_UNPROBED_TOKEN",
                    "kind": "secret",
                    "label": "Custom token",
                    "description": "",
                    "required": True,
                    "sensitive": True,
                    "process": None,
                    "source_location": None,
                    "options": [],
                    "validation": {},
                }
            ],
        )

        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[],
            ),
            patch(
                "simulate.services.harness_agent_versions.create_agent_version"
            ) as mock_create,
            patch("simulate.services.harness_agent_versions.queue_check") as mock_queue,
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow"
            ) as mock_start,
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            resume_build_with_inputs(
                job,
                inputs={"secret_values": {"CUSTOM_UNPROBED_TOKEN": "tok-123"}},
                user=user,
                base_url="https://platform.example",
                validate_live=True,
            )

        err = exc_info.value
        assert err.status_code == 422
        assert err.code == "build_resume_requires_agent_verification"
        assert "Agents page" in err.message
        assert "CUSTOM_UNPROBED_TOKEN" in err.details["field_errors"]
        assert err.details["unprobed_fields"] == ["CUSTOM_UNPROBED_TOKEN"]
        assert "tok-123" not in err.message
        assert "tok-123" not in json.dumps(err.details)
        mock_create.assert_not_called()
        mock_queue.assert_not_called()
        mock_start.assert_not_called()
        assert AgentVersion.objects.filter(agent_definition=definition).count() == 1
        job.refresh_from_db()
        assert job.agent_version_id == v1.id
        assert job.state == HostedHarnessJob.State.PARKED
        assert BUILD_USER_INPUTS_KEY not in (job.payload.get("metadata") or {})
        assert build_input_request_of(job) is not None

    @pytest.mark.parametrize("connector", ["livekit", "phone"])
    def test_livekit_and_phone_unprobed_agent_config_refused_with_422_up_front(
        self, user, workspace, connector
    ):
        from simulate.models import (
            AgentDefinition,
            AgentVersion,
            HarnessAgentVersionRuntime,
        )
        from simulate.services.harness_agent_versions import Status

        definition = AgentDefinition.objects.create(
            agent_name=f"{connector.title()} Config Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            inbound=True,
            organization=user.organization,
            workspace=workspace,
        )
        v1 = definition.create_version(
            description="Help callers.", commit_message="v1", status="active"
        )
        is_livekit = connector == "livekit"
        agent_cfg = (
            {"agent_name": "front-desk", "target_system_prompt": "Help callers."}
            if is_livekit
            else {
                "phone_number": "+14155550100",
                "target_system_prompt": "Help callers.",
            }
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=v1,
            agent_definition=definition,
            organization=user.organization,
            workspace=workspace,
            hash="sha256:" + ("d" if is_livekit else "e") * 64,
            source_kind=(
                HarnessAgentVersionRuntime.SourceKind.LIVEKIT
                if is_livekit
                else HarnessAgentVersionRuntime.SourceKind.PHONE
            ),
            source=(
                {"provider": "livekit", "agent_name": "front-desk"}
                if is_livekit
                else {"phone_number": "+14155550100"}
            ),
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
            preflight_status=Status.PASSED,
            agent_payload={
                "definition_owner": "connected",
                "connector": connector,
                "mode": "connect_only",
                "config": agent_cfg,
            },
        )
        job = _create_parked_db_job(
            user,
            workspace,
            connector=connector,
            mode="connect_only",
            agent_config=agent_cfg,
            agent_version=v1,
            fields=[
                {
                    "key": "target_system_prompt",
                    "kind": "agent_config",
                    "label": "Target system prompt",
                    "description": "",
                    "required": True,
                    "sensitive": False,
                    "process": None,
                    "source_location": None,
                    "options": [],
                    "validation": {},
                }
            ],
        )

        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_agent_versions.create_agent_version"
            ) as mock_create,
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow"
            ) as mock_start,
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            resume_build_with_inputs(
                job,
                inputs={
                    "agent_config": {"target_system_prompt": "Updated system prompt."}
                },
                user=user,
                base_url="https://platform.example",
                validate_live=True,
            )

        err = exc_info.value
        assert err.status_code == 422
        assert err.code == "build_resume_requires_agent_verification"
        assert "Agents page" in err.message
        assert "target_system_prompt" in err.details["field_errors"]
        assert err.details["unprobed_fields"] == ["target_system_prompt"]
        mock_create.assert_not_called()
        mock_start.assert_not_called()
        assert AgentVersion.objects.filter(agent_definition=definition).count() == 1
        job.refresh_from_db()
        assert job.agent_version_id == v1.id
        assert job.state == HostedHarnessJob.State.PARKED

    def test_version_not_ready_409_rolls_back_new_agent_version_and_repin(
        self, user, workspace
    ):
        from simulate.models import (
            AgentDefinition,
            AgentVersion,
            HarnessAgentVersionRuntime,
        )
        from simulate.services.harness_agent_versions import Status

        definition = AgentDefinition.objects.create(
            agent_name="LiveKit Voice Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            inbound=True,
            organization=user.organization,
            workspace=workspace,
        )
        v1 = definition.create_version(
            description="Help callers.", commit_message="v1", status="active"
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=v1,
            agent_definition=definition,
            organization=user.organization,
            workspace=workspace,
            hash="sha256:" + "a" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.LIVEKIT,
            source={"provider": "livekit", "agent_name": "front-desk"},
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
            preflight_status=Status.PASSED,
            agent_payload={
                "definition_owner": "connected",
                "connector": "livekit",
                "mode": "connect_only",
                "config": {
                    "agent_name": "front-desk",
                    "target_system_prompt": "Help callers.",
                },
            },
        )
        job = _create_parked_db_job(
            user,
            workspace,
            connector="livekit",
            mode="connect_only",
            agent_config={
                "agent_name": "front-desk",
                "target_system_prompt": "Help callers.",
            },
            agent_version=v1,
            fields=[
                {
                    "key": key,
                    "kind": "secret",
                    "label": key,
                    "description": "",
                    "required": True,
                    "sensitive": True,
                    "process": None,
                    "source_location": None,
                    "options": [],
                    "validation": {},
                }
                for key in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
            ],
        )
        ok_lk = ProbeResult(
            provider="livekit",
            label="LiveKit",
            aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
            ok=True,
            message="LiveKit accepted credentials.",
        )
        ok_target = ProbeResult(
            provider="livekit_target",
            label="LiveKit agent",
            aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
            ok=True,
            message="LiveKit agent front-desk joined.",
        )

        # Simulate a version whose preflight did not transition to PASSED inside the tx
        # (pass_from_probes returning None leaves v2 PENDING), proving the single
        # transaction.atomic() still rolls back v2 + re-pin when refuse_unready_pin raises 409.
        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[ok_lk],
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_provider_target",
                return_value=ok_target,
            ),
            patch(
                "simulate.services.harness_agent_versions.pass_from_probes",
                return_value=None,
            ),
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow"
            ) as mock_start,
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            resume_build_with_inputs(
                job,
                inputs={
                    "secret_values": {
                        "LIVEKIT_URL": "wss://demo.livekit.cloud",
                        "LIVEKIT_API_KEY": "APIdemo",
                        "LIVEKIT_API_SECRET": "s" * 32,
                    }
                },
                user=user,
                base_url="https://platform.example",
                validate_live=True,
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "version_not_ready"
        mock_start.assert_not_called()
        # Single atomic tx rolled back the newly created v2 and re-pin!
        assert AgentVersion.objects.filter(agent_definition=definition).count() == 1
        job.refresh_from_db()
        assert job.agent_version_id == v1.id
        assert job.state == HostedHarnessJob.State.PARKED
        assert BUILD_USER_INPUTS_KEY not in (job.payload.get("metadata") or {})
        assert build_input_request_of(job) is not None

    def test_livekit_fully_probed_credentials_pass_from_probes_and_queue(
        self, user, workspace
    ):
        from simulate.models import (
            AgentDefinition,
            HarnessAgentVersionRuntime,
        )
        from simulate.services.harness_agent_versions import Status

        definition = AgentDefinition.objects.create(
            agent_name="LiveKit Fully Probed Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            inbound=True,
            organization=user.organization,
            workspace=workspace,
        )
        v1 = definition.create_version(
            description="Help callers.", commit_message="v1", status="active"
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=v1,
            agent_definition=definition,
            organization=user.organization,
            workspace=workspace,
            hash="sha256:" + "f" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.LIVEKIT,
            source={"provider": "livekit", "agent_name": "front-desk"},
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
            preflight_status=Status.PASSED,
            agent_payload={
                "definition_owner": "connected",
                "connector": "livekit",
                "mode": "connect_only",
                "config": {
                    "agent_name": "front-desk",
                    "target_system_prompt": "Help callers.",
                },
            },
        )
        job = _create_parked_db_job(
            user,
            workspace,
            connector="livekit",
            mode="connect_only",
            agent_config={
                "agent_name": "front-desk",
                "target_system_prompt": "Help callers.",
            },
            agent_version=v1,
            fields=[
                {
                    "key": key,
                    "kind": "secret",
                    "label": key,
                    "description": "",
                    "required": True,
                    "sensitive": True,
                    "process": None,
                    "source_location": None,
                    "options": [],
                    "validation": {},
                }
                for key in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
            ],
        )
        ok_lk = ProbeResult(
            provider="livekit",
            label="LiveKit",
            aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
            ok=True,
            message="LiveKit accepted credentials.",
        )
        ok_target = ProbeResult(
            provider="livekit_target",
            label="LiveKit agent",
            aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
            ok=True,
            message="LiveKit agent front-desk joined.",
        )

        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[ok_lk],
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_provider_target",
                return_value=ok_target,
            ),
            patch("simulate.services.harness_agent_versions.queue_check") as mock_queue,
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow"
            ) as mock_start,
        ):
            resumed, point, applied = resume_build_with_inputs(
                job,
                inputs={
                    "secret_values": {
                        "LIVEKIT_URL": "wss://demo.livekit.cloud",
                        "LIVEKIT_API_KEY": "APIdemo",
                        "LIVEKIT_API_SECRET": "s" * 32,
                    }
                },
                user=user,
                base_url="https://platform.example",
                validate_live=True,
            )

        assert point == "validation"
        assert resumed.state == HostedHarnessJob.State.QUEUED
        assert applied.new_agent_version_id is not None
        assert applied.new_agent_version_number == 2
        mock_queue.assert_not_called()
        mock_start.assert_called_once()
        new_rt = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=applied.new_agent_version_id
        )
        assert new_rt.preflight_status == Status.PASSED
        assert new_rt.preflighted_at is not None

    def test_phone_fully_probed_routing_passes_from_probes_and_queues(
        self, user, workspace
    ):
        from simulate.models import (
            AgentDefinition,
            HarnessAgentVersionRuntime,
        )
        from simulate.services.harness_agent_versions import Status

        definition = AgentDefinition.objects.create(
            agent_name="Phone Routing Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            inbound=True,
            organization=user.organization,
            workspace=workspace,
        )
        v1 = definition.create_version(
            description="Help callers.", commit_message="v1", status="active"
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=v1,
            agent_definition=definition,
            organization=user.organization,
            workspace=workspace,
            hash="sha256:" + "9" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.PHONE,
            source={"phone_number": "+14155550000"},
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
            preflight_status=Status.PASSED,
            agent_payload={
                "definition_owner": "connected",
                "connector": "phone",
                "mode": "connect_only",
                "config": {
                    "phone_number": "+14155550000",
                    "target_system_prompt": "Help callers.",
                },
            },
        )
        job = _create_parked_db_job(
            user,
            workspace,
            connector="phone",
            mode="connect_only",
            agent_config={
                "phone_number": "+14155550000",
                "target_system_prompt": "Help callers.",
            },
            agent_version=v1,
            fields=[
                {
                    "key": "phone_number",
                    "kind": "agent_config",
                    "label": "Phone number",
                    "description": "",
                    "required": True,
                    "sensitive": False,
                    "process": None,
                    "source_location": None,
                    "options": [],
                    "validation": {},
                }
            ],
        )
        ok_routing = ProbeResult(
            provider="livekit_routing",
            label="LiveKit phone routing",
            aliases=(
                "LIVEKIT_URL",
                "LIVEKIT_API_KEY",
                "LIVEKIT_API_SECRET",
                "LIVEKIT_AGENT_NAME",
            ),
            ok=True,
            message="SIP inbound trunk routes calls cleanly.",
        )

        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_build_inputs._existing_credential_values",
                return_value={
                    "LIVEKIT_URL": "wss://demo.livekit.cloud",
                    "LIVEKIT_API_KEY": "APIdemo",
                    "LIVEKIT_API_SECRET": "s" * 32,
                    "LIVEKIT_AGENT_NAME": "support-bot",
                },
            ),
            patch(
                "simulate.services.phone_telephony.platform_phone_telephony",
                return_value={"SIP_OUTBOUND_FROM_NUMBER": "+14155550199"},
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[],
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_livekit_phone_routing",
                return_value=ok_routing,
            ),
            patch("simulate.services.harness_agent_versions.queue_check") as mock_queue,
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow"
            ) as mock_start,
        ):
            resumed, point, applied = resume_build_with_inputs(
                job,
                inputs={"agent_config": {"phone_number": "+14155550100"}},
                user=user,
                base_url="https://platform.example",
                validate_live=True,
            )

        assert point == "validation"
        assert resumed.state == HostedHarnessJob.State.QUEUED
        assert applied.new_agent_version_id is not None
        assert applied.new_agent_version_number == 2
        assert applied.updated_config_keys == ("phone_number",)
        mock_queue.assert_not_called()
        mock_start.assert_called_once()
        new_rt = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=applied.new_agent_version_id
        )
        assert new_rt.preflight_status == Status.PASSED
        assert new_rt.preflighted_at is not None

    def test_chat_code_agent_accepts_unprobed_secret_and_queues(self, user, workspace):
        from simulate.models import (
            AgentDefinition,
            HarnessAgentVersionRuntime,
        )
        from simulate.services.harness_agent_versions import Status

        definition = AgentDefinition.objects.create(
            agent_name="Chat Unprobed Secret Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=False,
            organization=user.organization,
            workspace=workspace,
        )
        v1 = definition.create_version(
            description="v1", commit_message="v1", status="active"
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=v1,
            agent_definition=definition,
            organization=user.organization,
            workspace=workspace,
            hash="sha256:" + "8" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={"repository": "acme/support-agent", "ref": "main"},
            trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
            preflight_status=Status.PASSED,
            agent_payload={"connector": "http", "config": {}},
        )
        job = _create_parked_db_job(
            user,
            workspace,
            agent_version=v1,
            fields=[
                {
                    "key": "MERCHANT_ID",
                    "kind": "secret",
                    "label": "Merchant ID",
                    "description": "",
                    "required": True,
                    "sensitive": True,
                    "process": "agent",
                    "source_location": None,
                    "options": [],
                    "validation": {},
                },
                {
                    "key": "CUSTOM_TOKEN",
                    "kind": "secret",
                    "label": "Custom token",
                    "description": "",
                    "required": True,
                    "sensitive": True,
                    "process": "agent",
                    "source_location": None,
                    "options": [],
                    "validation": {},
                },
            ],
        )

        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[],
            ),
            patch("simulate.services.harness_agent_versions.queue_check") as mock_queue,
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow"
            ) as mock_start,
        ):
            resumed, point, applied = resume_build_with_inputs(
                job,
                inputs={
                    "secret_values": {
                        "MERCHANT_ID": "m-42",
                        "CUSTOM_TOKEN": "tok-abc",
                    }
                },
                user=user,
                base_url="https://platform.example",
                validate_live=True,
            )

        assert point == "validation"
        assert resumed.state == HostedHarnessJob.State.QUEUED
        assert applied.new_agent_version_id is not None
        assert applied.new_agent_version_number == 2
        assert applied.configured_env_names == ("CUSTOM_TOKEN", "MERCHANT_ID")
        mock_queue.assert_called_once()
        mock_start.assert_called_once()

    def test_409_when_stop_workflow_still_running_or_attempt_cleanup_unverified(
        self, user, workspace
    ):
        from simulate.models import HostedHarnessAttempt

        job = _create_parked_db_job(user, workspace)

        # Case 1: Temporal gateway workflow is still running (TC-08 race).
        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=True,
            ),
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow"
            ) as mock_start,
        ):
            with pytest.raises(HostedHarnessError) as resume_err:
                resume_build_with_inputs(
                    job,
                    inputs={"secret_values": {"OPENAI_API_KEY": "sk-123"}},
                    user=user,
                    base_url="https://platform.example",
                    validate_live=False,
                )
            with pytest.raises(HostedHarnessError) as retry_err:
                retry_failed_build(job, user=user, base_url="https://platform.example")
        assert (resume_err.value.code, resume_err.value.status_code) == (
            "build_still_stopping",
            409,
        )
        assert resume_err.value.retryable is True
        assert (retry_err.value.code, retry_err.value.status_code) == (
            "build_still_stopping",
            409,
        )
        assert retry_err.value.retryable is True
        mock_start.assert_not_called()

        # Case 2: Temporal describe unreachable -> 503 scheduler_unavailable.
        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                side_effect=RuntimeError("temporal unavailable"),
            ),
            pytest.raises(HostedHarnessError) as unavail_err,
        ):
            resume_build_with_inputs(
                job,
                inputs={"secret_values": {"OPENAI_API_KEY": "sk-123"}},
                user=user,
                base_url="https://platform.example",
                validate_live=False,
            )
        assert (unavail_err.value.code, unavail_err.value.status_code) == (
            "scheduler_unavailable",
            503,
        )

        # Case 3: Attempt cleanup not verified -> 409 build_still_stopping inside tx.
        from datetime import timedelta

        from django.utils import timezone

        HostedHarnessAttempt.objects.create(
            job=job,
            attempt_number=1,
            token_hash="a" * 64,
            fence_hash="b" * 64,
            expires_at=timezone.now() + timedelta(hours=1),
            cleanup_verified_at=None,
        )
        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            pytest.raises(HostedHarnessError) as cleanup_err,
        ):
            resume_build_with_inputs(
                job,
                inputs={"secret_values": {"OPENAI_API_KEY": "sk-123"}},
                user=user,
                base_url="https://platform.example",
                validate_live=False,
            )
        assert (cleanup_err.value.code, cleanup_err.value.status_code) == (
            "build_still_stopping",
            409,
        )
        assert cleanup_err.value.retryable is True

    def test_409_when_already_running_run_job_or_rounds_exceeded(self, user, workspace):
        running = _create_parked_db_job(
            user,
            workspace,
            state=HostedHarnessJob.State.RUNNING,
            current_stage="validating_environment",
        )
        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            pytest.raises(HostedHarnessError) as err_running,
        ):
            resume_build_with_inputs(
                running,
                inputs={},
                user=user,
                base_url="https://platform.example",
                validate_live=False,
            )
        assert (err_running.value.code, err_running.value.status_code) == (
            "build_resume_not_paused",
            409,
        )

        over_rounds = _create_parked_db_job(
            user, workspace, rounds=MAX_BUILD_INPUT_ROUNDS + 1
        )
        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            pytest.raises(HostedHarnessError) as err_rounds,
        ):
            resume_build_with_inputs(
                over_rounds,
                inputs={"secret_values": {"OPENAI_API_KEY": "sk-123"}},
                user=user,
                base_url="https://platform.example",
                validate_live=False,
            )
        assert (err_rounds.value.code, err_rounds.value.status_code) == (
            "build_input_rounds_exceeded",
            409,
        )

    def test_503_revert_preserves_old_checkpoint_on_start_over_and_cleans_up_on_success(
        self, user, workspace
    ):
        job = _create_parked_db_job(user, workspace, resume_stage="scenarios")
        cp_key = f"harness-build-checkpoints/{job.organization_id}/{job.id}/kept.tar.gz"
        job.payload["metadata"][BUILD_CHECKPOINT_KEY]["object_key"] = cp_key
        job.save(update_fields=["payload"])

        # 503 on start_over MUST NOT delete the old checkpoint object before launch succeeds!
        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow",
                side_effect=RuntimeError("temporal down"),
            ),
            patch("simulate.services.harness_releases._remove") as mock_remove,
            pytest.raises(HostedHarnessError) as err,
        ):
            resume_build_with_inputs(
                job,
                inputs={"secret_values": {"OPENAI_API_KEY": "sk-valid"}},
                user=user,
                base_url="https://platform.example",
                start_over=True,
                validate_live=False,
            )

        assert (err.value.code, err.value.status_code) == ("scheduler_unavailable", 503)
        mock_remove.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.PARKED
        assert job.payload["metadata"][BUILD_CHECKPOINT_KEY]["object_key"] == cp_key
        assert build_input_request_of(job) is not None

        # Once workflow launch succeeds with start_over=True, the old checkpoint IS cleaned up!
        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow"
            ) as mock_start,
            patch("simulate.services.harness_releases._remove") as mock_remove,
        ):
            resumed, point, applied = resume_build_with_inputs(
                job,
                inputs={"secret_values": {"OPENAI_API_KEY": "sk-valid"}},
                user=user,
                base_url="https://platform.example",
                start_over=True,
                validate_live=False,
            )

        mock_start.assert_called_once()
        mock_remove.assert_called_once_with(cp_key)
        assert point == "start"
        assert resumed.state == HostedHarnessJob.State.QUEUED
        assert applied.configured_env_names == ("OPENAI_API_KEY",)
        job.refresh_from_db()
        assert BUILD_CHECKPOINT_KEY not in (job.payload.get("metadata") or {})

    def test_fully_probed_versioned_resume_passes_preflight_canonically(
        self, user, workspace
    ):
        from simulate.models import (
            AgentDefinition,
            HarnessAgentVersionRuntime,
        )
        from simulate.services.harness_agent_versions import Status

        definition = AgentDefinition.objects.create(
            agent_name="Chat Resume Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=False,
            organization=user.organization,
            workspace=workspace,
        )
        v1 = definition.create_version(
            description="v1", commit_message="v1", status="active"
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=v1,
            agent_definition=definition,
            organization=user.organization,
            workspace=workspace,
            hash="sha256:" + "b" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={"repository": "acme/support-agent", "ref": "main"},
            trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
            preflight_status=Status.PASSED,
            agent_payload={"connector": "http", "config": {}},
        )
        job = _create_parked_db_job(user, workspace, agent_version=v1)
        ok_probe = ProbeResult(
            provider="openai",
            label="OpenAI",
            aliases=("OPENAI_API_KEY",),
            ok=True,
            message="OpenAI accepted OPENAI_API_KEY.",
        )

        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[ok_probe],
            ),
            patch("simulate.services.harness_agent_versions.queue_check") as mock_queue,
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow"
            ) as mock_start,
        ):
            resumed, point, applied = resume_build_with_inputs(
                job,
                inputs={"secret_values": {"OPENAI_API_KEY": "sk-good-123"}},
                user=user,
                base_url="https://platform.example",
                validate_live=True,
            )

        assert point == "validation"
        assert resumed.state == HostedHarnessJob.State.QUEUED
        assert applied.new_agent_version_id is not None
        assert applied.new_agent_version_number == 2
        mock_queue.assert_not_called()
        mock_start.assert_called_once()
        new_rt = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=applied.new_agent_version_id
        )
        assert new_rt.preflight_status == Status.PASSED
        assert new_rt.preflighted_at is not None
        assert "probes" not in (new_rt.preflight_report or {})


@pytest.mark.django_db
class TestBuildResumeEndpointPermissionsAndSerialization:
    def test_viewer_gets_403_and_other_workspace_gets_404_on_build_resume(
        self, user, workspace
    ):
        from accounts.models import Workspace
        from accounts.tests.test_rbac_regressions import _member_client, _viewer_client

        job = _create_parked_db_job(user, workspace)
        url = f"/simulate/api/harness-environments/{job.id}/build/resume/"

        viewer = _viewer_client(user.organization, workspace)
        viewer_resp = viewer.post(
            url,
            {"secret_values": {"OPENAI_API_KEY": "sk-test"}},
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        assert viewer_resp.status_code == 403, viewer_resp.content

        other_ws = Workspace.objects.create(
            name="Other Workspace",
            organization=user.organization,
            created_by=user,
        )
        other_member = _member_client(user.organization, other_ws)
        cross_resp = other_member.post(
            url,
            {"secret_values": {"OPENAI_API_KEY": "sk-test"}},
            format="json",
            HTTP_X_WORKSPACE_ID=str(other_ws.id),
        )
        assert cross_resp.status_code == 404, cross_resp.content

    def test_build_resume_endpoint_accepts_typed_inputs_and_returns_202(
        self, user, workspace
    ):
        from accounts.tests.test_rbac_regressions import _member_client
        from simulate.serializers.harness_environment import (
            HarnessEnvironmentBuildResumeResponseSerializer,
        )

        job = _create_parked_db_job(
            user,
            workspace,
            fields=[
                {
                    "key": "OPENAI_API_KEY",
                    "kind": "secret",
                    "label": "OpenAI key",
                    "description": "",
                    "required": True,
                    "sensitive": True,
                    "process": None,
                    "source_location": None,
                    "options": [],
                    "validation": {},
                },
                {
                    "key": "max_tokens",
                    "kind": "agent_config",
                    "label": "Max tokens",
                    "description": "",
                    "required": False,
                    "sensitive": False,
                    "process": None,
                    "source_location": None,
                    "options": [],
                    "validation": {},
                },
            ],
        )
        member = _member_client(user.organization, workspace)
        ok_probe = ProbeResult(
            provider="openai",
            label="OpenAI",
            aliases=("OPENAI_API_KEY",),
            ok=True,
            message="OpenAI accepted OPENAI_API_KEY.",
        )

        with (
            patch("simulate.services.harness_usage.require_harness_authoring"),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_credential_probes.probe_all",
                return_value=[ok_probe],
            ),
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow"
            ) as mock_start,
        ):
            response = member.post(
                f"/simulate/api/harness-environments/{job.id}/build/resume/",
                {
                    "secret_values": {"OPENAI_API_KEY": "sk-valid-key"},
                    "agent_config": {"max_tokens": 512},
                    "answers": {"clarification": "Use US region"},
                },
                format="json",
                HTTP_X_WORKSPACE_ID=str(workspace.id),
            )

        assert response.status_code == 202, response.content
        body = response.json()
        assert body["environment_id"] == str(job.id)
        assert body["state"] == HostedHarnessJob.State.QUEUED
        assert body["resume_from"] == "validation"
        assert len(body["probes"]) == 1
        assert body["probes"][0]["ok"] is True
        serializer = HarnessEnvironmentBuildResumeResponseSerializer(data=body)
        assert serializer.is_valid(), serializer.errors
        mock_start.assert_called_once()

    def test_serialize_job_omits_process_logs_and_build_user_inputs_and_matches_typed_status_serializer(
        self, user, workspace
    ):
        from simulate.serializers.harness_job import HarnessJobStatusSerializer
        from simulate.services.harness_provider import serialize_job

        job = _create_parked_db_job(user, workspace)
        job.failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "agent_exited_before_ready",
            "message": "Agent exited",
            "details": {
                "process_logs": "Traceback... ModuleNotFoundError: No module named 'stripe'",
                "guest_log_tail": "internal sandbox stderr",
                "public_note": "kept",
            },
        }
        job.payload["metadata"][BUILD_USER_INPUTS_KEY] = {
            "answers": {"clarification": "internal answer"},
            "configured_env_names": ["OPENAI_API_KEY"],
        }
        job.save(update_fields=["failure", "payload"])

        serialized = serialize_job(job)

        failure_details = serialized["status"]["failure"]["details"]
        assert "process_logs" not in failure_details
        assert "guest_log_tail" not in failure_details
        assert failure_details["public_note"] == "kept"
        assert BUILD_USER_INPUTS_KEY not in serialized["job"]["metadata"]
        assert "object_key" not in (serialized["status"]["checkpoint"] or {})
        assert "object_key" not in (
            serialized["job"]["metadata"].get(BUILD_CHECKPOINT_KEY) or {}
        )
        assert serialized["status"]["failure_summary"]["owner"] == "agent_code"
        assert serialized["status"]["input_request"]["reason_code"] == (
            "target_runtime_configuration_missing"
        )
        status_serializer = HarnessJobStatusSerializer(data=serialized["status"])
        assert status_serializer.is_valid(), status_serializer.errors
