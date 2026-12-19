"""Staff build diagnosis of provider configuration failures."""

import pytest

from simulate.services.harness_build_diagnosis import diagnose_build_failure


@pytest.mark.parametrize(
    "alk_code",
    [
        "provider_import_public_capability_ambiguous",
        "provider_import_public_capability_invalid",
        "provider_lifecycle_connector_mismatch",
        "provider_tool_implementation_missing",
    ],
)
def test_a_provider_config_code_in_the_message_is_a_config_issue(alk_code):
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "repair_exhausted",
            "message": f"failed real-runtime validation: {alk_code}: detail",
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_config"
    assert diagnosis["code"] == alk_code


def test_another_code_does_not_read_the_message():
    diagnosis = diagnose_build_failure(
        {
            "domain": "infrastructure",
            "code": "guest_crashed",
            "message": "provider_tool_implementation_missing: detail",
        }
    )

    assert diagnosis is None or diagnosis["owner"] != "agent_config"


def test_agent1_world_door_failure_is_diagnosed_as_infrastructure():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "agent_exited_before_ready",
            "message": (
                "failed real-runtime validation: ProcessRuntimeError: "
                "depends_on/spawn_failed (world-door): [Errno 13] Permission denied: "
                "'/work/runtime-validation-a1b2c3/world_door.py'"
            ),
            "details": {
                "harness_failure": {
                    "domain": "agent",
                    "code": "compose_dependency_exited",
                    "process": "world-door",
                },
                "guest_log_tail": (
                    "PermissionError: [Errno 13] Permission denied: "
                    "'/work/runtime-validation-a1b2c3/world_door.py'"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "infrastructure"


def test_agent4_venv_os_error_13_is_diagnosed_as_infrastructure():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "agent_exited_before_ready",
            "message": "failed real-runtime validation: agent exited before ready",
            "details": {
                "guest_log_tail": (
                    "error: Failed to spawn: "
                    "'/work/runtime-validation-9f8e7d/.venv/bin/uvicorn' "
                    "(Permission denied (os error 13))"
                ),
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "infrastructure"


def test_user_source_permission_denied_stays_agent_code():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "agent_exited_before_ready",
            "message": "PermissionError: [Errno 13] Permission denied: '/work/source/app.py'",
            "details": {
                "guest_log_tail": "PermissionError: [Errno 13] Permission denied: '/work/source/app.py'",
            },
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"


def test_bundle_secret_material_detected_in_message_diagnoses_sealing_secret():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "sealing",
            "code": "build_failed",
            "cause": "unknown",
            "message": (
                "BundleError: bundle_secret_material_detected: "
                "data/examples.json: public_material_unreviewed_match"
            ),
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["code"] == "bundle_secret_material_detected"
    assert "hardcoded secret" in diagnosis["title"].lower()
    assert "data/examples.json" in (diagnosis["evidence_excerpt"] or "")
    assert "placeholder" in diagnosis["action_hint"].lower()
    assert "cannot approve" in diagnosis["action_hint"].lower()


def test_bundle_secret_material_detected_by_code_without_text_pattern():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "sealing",
            "code": "bundle_secret_material_detected",
            "cause": "unknown",
            "message": "public_material_unreviewed_match",
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["code"] == "bundle_secret_material_detected"
    assert "hardcoded secret" in diagnosis["title"].lower()
    assert "Environment values" in diagnosis["action_hint"]
    assert "cannot approve" in diagnosis["action_hint"].lower()


def test_bundle_secret_file_forbidden_diagnoses_restricted_file():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "stage": "sealing",
            "code": "build_failed",
            "cause": "unknown",
            "message": "BundleError: bundle_secret_file_forbidden: .env",
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["code"] == "bundle_secret_file_forbidden"
    assert "secret file" in diagnosis["title"].lower()
    assert ".env" in (diagnosis["evidence_excerpt"] or "")
    assert "Environment values" in diagnosis["action_hint"]


def test_generated_runtime_secret_material_detected_preserves_code_and_guidance():
    diagnosis = diagnose_build_failure(
        {
            "domain": "environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "message": (
                "GeneratedRuntimeError: generated_runtime_secret_material_detected: "
                '{"files": ["fake_data.py"], "total": 1}'
            ),
        }
    )

    assert diagnosis is not None
    assert diagnosis["owner"] == "agent_code"
    assert diagnosis["code"] == "generated_runtime_secret_material_detected"
    assert "hardcoded secret" in diagnosis["title"].lower()
    assert "fake_data.py" in (diagnosis["evidence_excerpt"] or "")
    assert "placeholder" in diagnosis["action_hint"].lower()
