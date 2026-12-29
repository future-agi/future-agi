"""Unit tests for certification failure ownership based on closed failure.cause."""

from __future__ import annotations

import pytest

from simulate.selectors.agent_fix import FailureOwner, check_failure

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("cause", "expected_owner"),
    [
        ("dependency_not_ready_in_time", FailureOwner.OURS),
        ("chat_target_timeout", FailureOwner.OURS),
        ("chat_target_refused", FailureOwner.USER),
        ("agent_crash", FailureOwner.USER),
        ("agent_start_timeout", FailureOwner.USER),
        ("unknown", FailureOwner.USER),
        (None, FailureOwner.USER),
    ],
)
def test_certification_failure_owner_uses_closed_cause_not_message_text(
    cause, expected_owner
):
    """A spoofed timeout phrase in the guest-visible message must never transfer
    ownership of a user/unknown certification failure to the platform."""
    failure = {
        "domain": "environment",
        "code": "authoring_runtime_validation_failed",
        "message": (
            "chat_target_failed: ReadTimeout: timed out; depends_on/depends_on_timeout"
        ),
    }
    if cause is not None:
        failure["cause"] = cause

    result = check_failure(failure)
    assert result is not None
    assert result.owner is expected_owner
    assert result.code == "authoring_runtime_validation_failed"
    assert "ReadTimeout" in result.message


def test_certification_failure_unknown_cause_preserves_platform_domain():
    """When cause is unknown or absent, ownership follows the recorded domain."""
    result = check_failure(
        {
            "domain": "platform",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "message": "sandbox exited unexpectedly",
        }
    )
    assert result is not None
    assert result.owner is FailureOwner.OURS


def test_certification_failure_agent_cause_overrides_platform_domain():
    """Explicit agent_* and chat_target_refused causes stay user-owned."""
    for cause in ("agent_nonzero_exit", "chat_target_refused"):
        result = check_failure(
            {
                "domain": "platform",
                "code": "authoring_runtime_validation_failed",
                "cause": cause,
                "message": "depends_on/depends_on_timeout",
            }
        )
        assert result is not None
        assert result.owner is FailureOwner.USER
