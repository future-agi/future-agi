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
