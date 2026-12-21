"""Unit tests for FailureCause.CAPABILITY_LOST outcome handling and attribution."""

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
from simulate.services.harness_failure_attribution import (
    Attribution,
    attribute,
)
from simulate.services.hosted_harness_gateway import (
    FAILURE_CAUSES,
    FailureCause,
    closed_failure_cause,
)

pytestmark = pytest.mark.unit


def test_capability_lost_is_closed_worded_and_hides_guest_text():
    assert FailureCause.CAPABILITY_LOST == "capability_lost"
    assert FailureCause.CAPABILITY_LOST in FAILURE_CAUSES
    assert closed_failure_cause("capability_lost") == "capability_lost"
    assert FailureCause.CAPABILITY_LOST in CAUSE_WORDS

    failure = {
        "domain": "infrastructure",
        "stage": "running_scenarios",
        "code": "capability_lost",
        "message": "internal host detail should not leak",
        "cause": FailureCause.CAPABILITY_LOST,
    }
    assert failure_cause(failure) == "capability_lost"
    rendered = coding_agent_failure_message(failure)
    assert "(cause: capability_lost)" in rendered
    assert "internal host detail should not leak" not in rendered


def test_capability_lost_is_attributed_as_platform_internal_not_agent_failure():
    verdict = attribute(
        exit_code=1,
        platform_cause=FailureCause.CAPABILITY_LOST,
        guest=None,
        preflight_reason=None,
        message="capability disconnected mid-run",
    )
    assert verdict.attribution == Attribution.PLATFORM_INTERNAL
    assert verdict.code == "internal_error"
    assert verdict.evidence_source == "platform"


def test_harness_serializers_forward_capability_lost_cause():
    failure_ser = HarnessFailureSerializer(
        data={
            "domain": "infrastructure",
            "stage": "running_scenarios",
            "code": "capability_lost",
            "message": "Capability lost during run",
            "cause": str(FailureCause.CAPABILITY_LOST),
        }
    )
    assert failure_ser.is_valid(), failure_ser.errors
    assert failure_ser.validated_data["cause"] == "capability_lost"

    receipt_ser = HarnessResultReceiptSerializer(
        data={
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(uuid4()),
            "attempt_id": str(uuid4()),
            "attempt_number": 1,
            "scenario_key": "capability_check",
            "scenario_id": str(uuid4()),
            "scenario_attempt": 1,
            "world_index": 0,
            "status": "errored",
            "sub_goals": [],
            "evaluations": [],
            "call": None,
            "failure": {
                "domain": "infrastructure",
                "stage": "running_scenarios",
                "code": "capability_lost",
                "message": "Capability lost during run",
                "cause": FailureCause.CAPABILITY_LOST,
            },
            "digest": "sha256:" + ("b" * 64),
        }
    )
    assert receipt_ser.is_valid(), receipt_ser.errors
    assert (
        receipt_ser.validated_data["failure"]["cause"] == FailureCause.CAPABILITY_LOST
    )
