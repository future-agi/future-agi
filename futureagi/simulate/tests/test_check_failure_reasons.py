"""Why a version's check failed, as the version row tells it."""

import pytest

from simulate.models import HarnessAgentVersionRuntime
from simulate.services.agent_version_steps import (
    check_failure,
    reading_provider_failure,
)

Status = HarnessAgentVersionRuntime.PreflightStatus


def _failed(report):
    return HarnessAgentVersionRuntime(
        preflight_status=Status.FAILED, preflight_report=report
    )


def test_missing_credentials_are_named():
    failure = check_failure(
        _failed({"missing": ["LIVEKIT_URL", "LIVEKIT_API_KEY"], "checks": []})
    )

    assert failure == {
        "code": "credentials_missing",
        "message": "Missing credentials: LIVEKIT_API_KEY, LIVEKIT_URL",
        "retryable": False,
        "missing": ["LIVEKIT_API_KEY", "LIVEKIT_URL"],
    }


def test_missing_credential_files_are_marked_as_files():
    failure = check_failure(
        _failed(
            {
                "missing": ["GOOGLE_APPLICATION_CREDENTIALS_JSON", "LIVEKIT_URL"],
                "checks": [
                    {
                        "id": "credential_files",
                        "label": "Credential files",
                        "status": "failed",
                        "missing": ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
                    }
                ],
            }
        )
    )

    assert failure["missing"] == [
        "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        "LIVEKIT_URL",
    ]
    assert failure["files"] == ["GOOGLE_APPLICATION_CREDENTIALS_JSON"]


def test_a_file_the_scan_requires_is_marked_without_its_check():
    failure = check_failure(
        _failed(
            {
                "missing": ["GOOGLE_APPLICATION_CREDENTIALS_JSON"],
                "source_scan": {
                    "required_files": ["GOOGLE_APPLICATION_CREDENTIALS_JSON"]
                },
                "checks": [],
            }
        )
    )

    assert failure["files"] == ["GOOGLE_APPLICATION_CREDENTIALS_JSON"]


def test_another_failed_check_explains_the_failure_instead_of_positive_label():
    failure = check_failure(
        _failed(
            {
                "checks": [
                    {"id": "source", "label": "Source reachable", "status": "passed"},
                    {
                        "id": "provider_target",
                        "label": "Provider agent reachable",
                        "status": "failed",
                    },
                ]
            }
        )
    )

    assert failure["code"] == "provider_target_failed"
    assert failure["message"] != "Provider agent reachable"
    assert "couldn't reach" in failure["message"].lower()


def test_provider_target_reason_codes_produce_specific_messages():
    not_found = check_failure(
        _failed(
            {
                "checks": [
                    {
                        "id": "provider_target",
                        "label": "Provider agent reachable",
                        "status": "failed",
                        "reason_code": "not_found",
                    }
                ]
            }
        )
    )
    offline = check_failure(
        _failed(
            {
                "checks": [
                    {
                        "id": "provider_target",
                        "label": "Provider agent reachable",
                        "status": "failed",
                        "reason_code": "worker_not_joined",
                    }
                ]
            }
        )
    )
    assert "channel" in not_found["message"].lower()
    assert "livekit" in offline["message"].lower()


def test_credentials_valid_failure_names_invalid_and_unverified_aliases():
    rejected = check_failure(
        _failed(
            {
                "invalid": ["RETELL_API_KEY"],
                "checks": [
                    {
                        "id": "credentials_valid",
                        "label": "Credentials accepted by provider",
                        "status": "failed",
                    }
                ],
            }
        )
    )
    unverified = check_failure(
        _failed(
            {
                "unverified": ["VAPI_API_KEY"],
                "checks": [
                    {
                        "id": "credentials_valid",
                        "label": "Credentials accepted by provider",
                        "status": "failed",
                    }
                ],
            }
        )
    )
    assert "RETELL_API_KEY" in rejected["message"]
    assert "rejected" in rejected["message"].lower()
    assert "VAPI_API_KEY" in unverified["message"]
    assert "verify" in unverified["message"].lower()


def test_report_error_has_a_non_empty_message():
    failure = check_failure(_failed({"error": "preflight_error", "checks": []}))

    assert failure["code"] == "preflight_error"
    assert failure["message"]
    assert failure["retryable"] is True


def test_a_reading_failure_still_comes_first():
    failure = check_failure(
        _failed(
            {
                "missing": ["LIVEKIT_URL"],
                "reading": {"status": "failed", "code": "agent_reading_crashed"},
            }
        )
    )

    assert failure["code"] == "agent_reading_crashed"


def test_a_passed_check_has_no_failure():
    passed = HarnessAgentVersionRuntime(
        preflight_status=Status.PASSED, preflight_report={"missing": ["X"]}
    )

    assert check_failure(passed) is None


def _reading_failed(details="absent", code="agent_reading_model_error"):
    reading = {"status": "failed", "code": code, "message": "x", "retryable": True}
    if details != "absent":
        reading["details"] = details
    return _failed({"reading": reading})


@pytest.mark.parametrize(
    ("details", "kind"),
    [
        ({"status": 429}, "provider_busy"),
        ({"status": 503}, "provider_busy"),
        ({"status": 403}, "gateway_denied"),
        ({"status": 403, "code": "permission_denied"}, "gateway_denied"),
        ({"status": 403, "code": "provider_403"}, "provider_refused"),
    ],
)
def test_a_model_error_carries_the_provider_failure_kind(details, kind):
    failure = check_failure(_reading_failed(details))

    assert failure["provider_failure"] == kind
    assert "provider_status" not in failure


@pytest.mark.parametrize(
    "details",
    ["absent", None, "429", ["status", 429], {}, {"status": None}, {"status": True}]
    + [{"status": 99}, {"status": 600}, {"status": "429"}, {"status": 400}],
)
def test_a_model_error_without_a_classified_status_has_no_kind(details):
    failure = check_failure(_reading_failed(details))

    assert failure["code"] == "agent_reading_model_error"
    assert "provider_failure" not in failure


def test_only_a_model_error_carries_the_kind():
    failure = check_failure(
        _reading_failed({"status": 429}, code="agent_reading_call_limit")
    )

    assert "provider_failure" not in failure


@pytest.mark.parametrize("reading", [None, "x", [], {}, {"details": {"status": 429}}])
def test_the_helper_gives_nothing_for_a_record_that_is_not_a_model_error(reading):
    assert reading_provider_failure(reading) == {}


def test_the_helper_names_the_kind_for_a_model_error_record():
    reading = {"code": "agent_reading_model_error", "details": {"status": 401}}

    assert reading_provider_failure(reading) == {"provider_failure": "gateway_denied"}
