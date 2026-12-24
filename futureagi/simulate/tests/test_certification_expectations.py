"""Expectation-driven reconciliation tests (completed, refused, failed, parked)."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import (
    CertificationCampaign,
    CertificationCase,
    HostedHarnessAttempt,
    HostedHarnessCleanupReceipt,
    HostedHarnessEvent,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.services.certification_runners import reconcile_expectation

pytestmark = pytest.mark.django_db(transaction=True)


def _make_campaign(organization, workspace, suffix="exp"):
    return CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id=f"gke-release:{suffix}:snap",
        deployment_identity={"alk_snapshot": {"name": "alk-prod", "digest": "snap-1"}},
        suite_key="production_agents_v2",
        tier="full",
        suite_digest="sha256:" + "e" * 64,
        normalized_suite={"defaults": {}},
        idempotency_key=f"cert:{suffix}",
    )


def _make_job_with_attempt(
    organization,
    workspace,
    *,
    state,
    suffix,
    payload=None,
    terminal_failure=None,
    cleanup_verified=True,
):
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=f"job-{suffix}",
        request_digest="sha256:" + "0" * 64,
        schema_version="1.4",
        seed=1,
        scenario_count=2,
        artifact_level="full",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        state=state,
        current_attempt_number=1,
        payload=payload or {"metadata": {"certification": {"case_key": suffix}}},
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        state=state if state != HostedHarnessJob.State.PARKED else "completed",
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
        snapshot_name="alk-prod",
        snapshot_digest="snap-1",
        terminal_event_received=(state == HostedHarnessJob.State.COMPLETED),
        terminal_stage=state,
        manifest_acked=(state == HostedHarnessJob.State.COMPLETED),
        terminal_failure=terminal_failure,
    )
    if state == HostedHarnessJob.State.COMPLETED:
        HostedHarnessEvent.no_workspace_objects.create(
            attempt=attempt,
            sequence=1,
            event_type="terminal",
            accepted=True,
            emitted_at=timezone.now(),
            payload={"certification": {"case_key": suffix}},
        )
    if cleanup_verified is not None:
        HostedHarnessCleanupReceipt.no_workspace_objects.create(
            attempt=attempt,
            verified_absent=cleanup_verified,
        )
    return job, attempt


def test_build_verify_checks_authored_scenarios_and_cleanup(organization, workspace):
    campaign = _make_campaign(organization, workspace, "build-ok")
    job, _ = _make_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.COMPLETED,
        suffix="build-ok",
    )
    for i in range(3):
        HostedHarnessScenario.no_workspace_objects.create(
            job=job, scenario_key=f"sc_{i}", number=i + 1
        )
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="build-ok",
        sequence=0,
        idempotency_key="cert:build-ok:case",
        hosted_harness_job=job,
        spec={
            "case_key": "build-ok",
            "verify": "build",
            "expect": {"outcome": "completed"},
            "scenario_count": 3,
        },
    )
    res = reconcile_expectation(case)
    assert res["ok"] is True, res

    # Expecting 4 scenarios when only 3 were authored fails evidence check
    case.spec["scenario_count"] = 4
    res_short = reconcile_expectation(case)
    assert res_short["ok"] is False
    assert "authored_scenarios" in res_short["missing"]


def test_parked_job_with_completed_expectation_fails_fast_as_configuration(
    organization, workspace
):
    campaign = _make_campaign(organization, workspace, "parked-fail")
    payload = {
        "metadata": {
            "certification": {"case_key": "parked-fail"},
            "build_checkpoint": {
                "reason": "needs_input",
                "attempt_number": 1,
                "input_request": {"fields": [{"name": "TAVILY_API_KEY"}]},
            },
        }
    }
    job, _ = _make_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.PARKED,
        suffix="parked-fail",
        payload=payload,
    )
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="parked-fail",
        sequence=0,
        idempotency_key="cert:parked-fail:case",
        hosted_harness_job=job,
        spec={
            "case_key": "parked-fail",
            "verify": "build",
            "expect": {"outcome": "completed"},
        },
    )
    res = reconcile_expectation(case)
    assert res["ok"] is False
    assert res["failure_class"] == "configuration"
    assert "TAVILY_API_KEY" in res["checks"]["job_not_parked"]["detail"]


def test_parked_expectation_matches_fields_and_cleanup(organization, workspace):
    campaign = _make_campaign(organization, workspace, "parked-ok")
    payload = {
        "metadata": {
            "certification": {"case_key": "parked-ok"},
            "build_checkpoint": {
                "reason": "needs_input",
                "attempt_number": 1,
                "input_request": {
                    "fields": [{"name": "TAVILY_API_KEY"}, {"name": "EXTRA_KEY"}]
                },
            },
        }
    }
    job, _ = _make_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.PARKED,
        suffix="parked-ok",
        payload=payload,
    )
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="parked-ok",
        sequence=0,
        idempotency_key="cert:parked-ok:case",
        hosted_harness_job=job,
        spec={
            "case_key": "parked-ok",
            "verify": "build",
            "expect": {"outcome": "parked", "fields": ["TAVILY_API_KEY"]},
        },
    )
    assert reconcile_expectation(case)["ok"] is True

    case.spec["expect"]["fields"] = ["MISSING_KEY"]
    bad = reconcile_expectation(case)
    assert bad["ok"] is False
    assert "parked_fields" in bad["missing"]


def test_refused_expectation_verifies_code_and_zero_jobs(organization, workspace):
    campaign = _make_campaign(organization, workspace, "refused")
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="mcp_agent_fastapi_ws",
        sequence=0,
        idempotency_key="cert:refused:case",
        spec={
            "case_key": "mcp_agent_fastapi_ws",
            "expect": {"outcome": "refused", "code": "secret_in_repo"},
        },
        failure_detail={"refusal": {"code": "secret_in_repo", "status": 422}},
    )
    assert reconcile_expectation(case)["ok"] is True

    # Wrong code -> configuration failure
    case.failure_detail = {"refusal": {"code": "other_error", "status": 400}}
    bad = reconcile_expectation(case)
    assert bad["ok"] is False
    assert bad["failure_class"] == "configuration"
    assert "refusal_code" in bad["missing"]

    # Unexpected job row -> fails no_job_created
    case.failure_detail = {"refusal": {"code": "secret_in_repo", "status": 422}}
    HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key="cert:refused:case",
        request_digest="sha256:" + "0" * 64,
        schema_version="1.4",
        seed=1,
        scenario_count=2,
        artifact_level="full",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessJob.State.QUEUED,
        payload={},
    )
    leaked = reconcile_expectation(case)
    assert leaked["ok"] is False
    assert "no_job_created" in leaked["missing"]


def test_failed_expectation_matches_code_attribution_and_cleanup(
    organization, workspace
):
    campaign = _make_campaign(organization, workspace, "failed-ok")
    job, _ = _make_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.FAILED,
        suffix="failed-ok",
        terminal_failure={
            "code": "cua_endpoint_auth_failed",
            "attribution": "user_actionable",
        },
    )
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="remote_cua_wrong_token",
        sequence=0,
        idempotency_key="cert:failed-ok:case",
        hosted_harness_job=job,
        spec={
            "case_key": "remote_cua_wrong_token",
            "expect": {
                "outcome": "failed",
                "code": "cua_endpoint_auth_failed",
                "attribution": "user_actionable",
            },
        },
    )
    assert reconcile_expectation(case)["ok"] is True

    case.spec["expect"]["code"] = "different_failure"
    bad = reconcile_expectation(case)
    assert bad["ok"] is False
    assert "failure_code" in bad["missing"]
