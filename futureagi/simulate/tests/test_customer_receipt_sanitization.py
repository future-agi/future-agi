"""Regression tests for customer-safe receipt sanitization across run reads."""

from __future__ import annotations

import json

import pytest

from simulate.models import (
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
)
from simulate.services.harness_provider import (
    _sanitize_customer_receipt,
    serialize_job,
)
from simulate.services.hosted_harness_conversation import (
    conversation_run_status,
    conversation_runs,
    ensure_conversation,
)

_INTERNAL_DIAG = (
    "Traceback (most recent call last):\n"
    "  File /work/source/fi/alk/harness/runner.py, line 42, in run\n"
    "RuntimeError: fi.alk.harness.process_runtime crashed at /tmp/sandbox/sock"
)


def _dirty_receipt(failure_value) -> dict:
    return {
        "scenario_key": "case-1",
        "call": {
            "turns": 3,
            "duration_ms": 4200,
            "stop_reason": f"ended: {_INTERNAL_DIAG}",
        },
        "sub_goals": [
            {
                "name": "verify_refund",
                "held": False,
                "judged": True,
                "reason": f"check failed: {_INTERNAL_DIAG}",
            }
        ],
        "evaluations": [
            {
                "name": "accuracy",
                "score": 0.0,
                "reason": f"eval error: {_INTERNAL_DIAG}",
            }
        ],
        "failure": failure_value,
    }


def _assert_no_internal_markers(payload) -> None:
    blob = json.dumps(payload)
    assert "Traceback (most recent call last)" not in blob
    assert "/work/source/" not in blob
    assert "fi.alk.harness" not in blob


def test_sanitize_customer_receipt_handles_non_dict_failure_and_call_fields() -> None:
    sanitized = _sanitize_customer_receipt(_dirty_receipt(_INTERNAL_DIAG))

    assert isinstance(sanitized["failure"], dict)
    assert isinstance(sanitized["failure"]["message"], str)
    assert sanitized["failure"]["message"]
    assert sanitized["call"]["turns"] == 3
    assert sanitized["sub_goals"][0]["name"] == "verify_refund"
    assert sanitized["evaluations"][0]["name"] == "accuracy"
    _assert_no_internal_markers(sanitized)


@pytest.mark.django_db
def test_serialize_job_sanitizes_customer_receipts_when_attribution_disabled(
    organization, workspace, settings
) -> None:
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = False
    job = HostedHarnessJob.objects.create(
        organization=organization,
        workspace=workspace,
        payload={"source": {"kind": "github"}, "agent": {"connector": "auto"}},
        scenario_count=2,
        state=HostedHarnessJob.State.FAILED,
    )
    HostedHarnessReceipt.objects.create(
        job=job,
        attempt_number=1,
        scenario_key="case-1",
        status="failed",
        body=_dirty_receipt({"code": "internal_crash", "message": _INTERNAL_DIAG}),
    )
    HostedHarnessReceipt.objects.create(
        job=job,
        attempt_number=1,
        scenario_key="case-2",
        status="failed",
        body=_dirty_receipt(_INTERNAL_DIAG),
    )

    customer_out = serialize_job(job, audience="customer")
    assert len(customer_out["receipts"]) == 2
    _assert_no_internal_markers(customer_out["receipts"])

    staff_out = serialize_job(job, audience="staff")
    assert "fi.alk.harness" in json.dumps(staff_out["receipts"])


@pytest.mark.django_db
def test_conversation_run_status_sanitizes_receipts_for_customer(
    organization, workspace, settings
) -> None:
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = False
    job = HostedHarnessJob.objects.create(
        organization=organization,
        workspace=workspace,
        payload={"source": {"kind": "github"}, "agent": {"connector": "auto"}},
        scenario_count=1,
        state=HostedHarnessJob.State.FAILED,
    )
    HostedHarnessReceipt.objects.create(
        job=job,
        attempt_number=1,
        scenario_key="case-1",
        status="failed",
        body=_dirty_receipt(_INTERNAL_DIAG),
    )
    conversation = ensure_conversation(job)

    customer_status = conversation_run_status(conversation)
    assert len(customer_status["receipts"]) == 1
    _assert_no_internal_markers(customer_status["receipts"])

    staff_status = conversation_run_status(conversation, audience="staff")
    assert "fi.alk.harness" in json.dumps(staff_status["receipts"])


@pytest.mark.django_db
def test_conversation_runs_detail_sanitizes_all_call_fields_when_attribution_disabled(
    organization, workspace, settings
) -> None:
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = False
    env_job = HostedHarnessJob.objects.create(
        organization=organization,
        workspace=workspace,
        payload={"source": {"kind": "github"}, "agent": {"connector": "auto"}},
        scenario_count=1,
        state=HostedHarnessJob.State.COMPLETED,
    )
    run_job = HostedHarnessJob.objects.create(
        organization=organization,
        workspace=workspace,
        environment=env_job,
        payload={"source": {"kind": "github"}, "agent": {"connector": "auto"}},
        scenario_count=1,
        state=HostedHarnessJob.State.FAILED,
    )
    scenario = HostedHarnessScenario.objects.create(
        job=run_job,
        number=1,
        scenario_key="case-1",
        name="Refund case",
    )
    HostedHarnessReceipt.objects.create(
        job=run_job,
        scenario=scenario,
        attempt_number=1,
        scenario_key="case-1",
        status="failed",
        body=_dirty_receipt(_INTERNAL_DIAG),
    )
    conversation = ensure_conversation(env_job)

    detail = conversation_runs(
        conversation, run_id=str(run_job.id), audience="customer"
    )
    assert len(detail["calls"]) == 1
    _assert_no_internal_markers(detail["calls"])
