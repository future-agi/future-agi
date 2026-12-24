"""Unit tests for voice FailureCause values and HarnessFailureSerializer cause forwarding."""

from __future__ import annotations

from uuid import uuid4

import pytest

from simulate.selectors.held_back import (
    CAUSE_WORDS,
    coding_agent_failure_message,
    failure_cause,
)
from simulate.serializers.hosted_harness import (
    HarnessFailureSerializer,
    HarnessResultReceiptSerializer,
)
from simulate.services.hosted_harness_gateway import (
    FAILURE_CAUSES,
    UNKNOWN_FAILURE_CAUSE,
    FailureCause,
    closed_failure_cause,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("member", "expected"),
    [
        (FailureCause.VOICE_AGENT_NEVER_ANSWERED, "voice_agent_never_answered"),
        (FailureCause.VOICE_AGENT_NEVER_SPOKE, "voice_agent_never_spoke"),
    ],
)
def test_voice_failure_causes_are_closed_and_worded(member, expected):
    assert member == expected
    assert member in FAILURE_CAUSES
    assert closed_failure_cause(expected) == expected
    assert closed_failure_cause("unrecognized_voice_cause") == UNKNOWN_FAILURE_CAUSE
    assert member in CAUSE_WORDS

    failure = {
        "domain": "agent",
        "stage": "running_scenarios",
        "code": "call_aborted",
        "message": "raw guest secret detail",
        "cause": expected,
    }
    assert failure_cause(failure) == expected
    rendered = coding_agent_failure_message(failure)
    assert f"(cause: {expected})" in rendered
    assert "raw guest secret detail" not in rendered


@pytest.mark.parametrize(
    "cause",
    [
        FailureCause.VOICE_AGENT_NEVER_ANSWERED,
        FailureCause.VOICE_AGENT_NEVER_SPOKE,
    ],
)
def test_harness_failure_serializer_forwards_cause(cause):
    serializer = HarnessFailureSerializer(
        data={
            "domain": "agent",
            "stage": "running_scenarios",
            "code": "voice_dispatch_unacknowledged",
            "message": "Voice dispatch was not acknowledged",
            "cause": str(cause),
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["cause"] == str(cause)


def test_harness_failure_serializer_omits_null_cause_and_rejects_blank():
    without_cause = HarnessFailureSerializer(
        data={
            "domain": "agent",
            "stage": "running_scenarios",
            "code": "call_failed",
            "message": "Call aborted",
        }
    )
    assert without_cause.is_valid(), without_cause.errors
    assert "cause" not in without_cause.validated_data
    assert failure_cause(without_cause.validated_data) is None

    null_cause = HarnessFailureSerializer(
        data={
            "domain": "agent",
            "stage": "running_scenarios",
            "code": "call_failed",
            "message": "Call aborted",
            "cause": None,
        }
    )
    assert null_cause.is_valid(), null_cause.errors
    assert "cause" not in null_cause.validated_data
    assert failure_cause(null_cause.validated_data) is None

    blank_cause = HarnessFailureSerializer(
        data={
            "domain": "agent",
            "stage": "running_scenarios",
            "code": "call_failed",
            "message": "Call aborted",
            "cause": "",
        }
    )
    assert not blank_cause.is_valid()
    assert "cause" in blank_cause.errors


def test_harness_result_receipt_serializer_preserves_failure_cause():
    serializer = HarnessResultReceiptSerializer(
        data={
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(uuid4()),
            "attempt_id": str(uuid4()),
            "attempt_number": 1,
            "scenario_key": "voice_greeting",
            "scenario_id": str(uuid4()),
            "scenario_attempt": 1,
            "world_index": 0,
            "status": "errored",
            "sub_goals": [],
            "evaluations": [],
            "call": None,
            "failure": {
                "domain": "agent",
                "stage": "running_scenarios",
                "code": "voice_dispatch_unacknowledged",
                "message": "Voice dispatch was not acknowledged",
                "cause": FailureCause.VOICE_AGENT_NEVER_ANSWERED,
            },
            "digest": "sha256:" + ("a" * 64),
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert (
        serializer.validated_data["failure"]["cause"]
        == FailureCause.VOICE_AGENT_NEVER_ANSWERED
    )
