"""Severity authority tests: real database writes, no paid model calls."""

import json
import uuid
from datetime import timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from tracer.models.trace_grouping import TraceGroupingAttempt, TraceGroupingSeverityJob
from tracer.services.grouping import accounting, severity
from tracer.services.grouping.control import GroupingConflict, GroupingControlError
from tracer.services.grouping.human_edits import edit_grouping_issue
from tracer.services.grouping.publish import _new_issue
from tracer.tests.test_grouping_runtime import _claimed_runtime

pytestmark = pytest.mark.django_db


@pytest.fixture
def assessment(observe_project, monkeypatch):
    with override_settings(
        ERROR_FEED_GROUPING_ENABLED=True,
        ERROR_FEED_GROUPING_ALL_PROJECTS=True,
        ERROR_FEED_GROUPING_DEBOUNCE_SECONDS=0,
        ERROR_FEED_GROUPING_PROJECT_BUDGET_USD="10",
        ERROR_FEED_GROUPING_WORK_BUDGET_USD="10",
        ERROR_FEED_GROUPING_TENANT_BUDGET_USD="10",
    ):
        report, claim = _claimed_runtime(observe_project, monkeypatch)
        attempt = TraceGroupingAttempt.no_workspace_objects.select_related(
            "work__scope"
        ).get(pk=claim["attempt_id"])
        finding = report.findings.get()
        issue = _new_issue(
            attempt.work.scope, {"mechanism": "Wrong identifier"}, [str(finding.id)]
        )
        finding.cluster = issue.cluster
        finding.save(update_fields=["cluster"])
        severity.enqueue_severity(issue=issue, attempt=attempt)
        TraceGroupingSeverityJob.no_workspace_objects.update(not_before=timezone.now())
        severity_claim = severity.claim_severity(worker_id="test-severity", limit=1)[
            "claims"
        ][0]
        assert severity_claim["organization_name"] == (
            observe_project.organization.display_name
            or observe_project.organization.name
        )
        assert severity_claim["project_name"] == observe_project.name
        yield issue, attempt, severity_claim


def _receipt(attempt, claim, grade="high", citations=None, layer="prompt"):
    evidence = claim["snapshot"]["members"][0]
    item = evidence["evidence"][0]
    result = {
        "severity": grade,
        "reason": "Supported task failure.",
        "citations": citations
        if citations is not None
        else [
            {
                "occurrence_id": evidence["occurrence_id"],
                "ref": item["ref"],
                "digest": item["digest"],
            }
        ],
    }
    if claim["policy_version"] == severity.SEVERITY_POLICY_VERSION:
        result["fix_layer"] = {
            "layer": layer
            if grade != "insufficient_evidence"
            else "insufficient_evidence",
            "reason": "Require checking the identifier against the supplied evidence.",
            "citations": result["citations"],
        }
    args = {
        "attempt_id": attempt.id,
        "severity_job_id": uuid.UUID(claim["attempt_id"]),
        "lease_token": claim["lease_token"],
        "request_key": f"severity:{claim['attempt_id']}:test",
        "request_digest": "sha256:" + "a" * 64,
    }
    receipt = accounting.reserve_call(**args, max_cost_usd="0.10")
    accounting.settle_call(
        **args,
        status="unknown",
        result=result,
        model_used="gemini-3.8-flash",
        input_tokens=100,
        output_tokens=30,
    )
    return uuid.UUID(receipt["receipt_id"])


@pytest.mark.parametrize(
    "grade,priority",
    [("critical", "urgent"), ("high", "high"), ("medium", "medium"), ("low", "low")],
)
def test_assessment_updates_metadata_and_replays_idempotently(
    assessment, grade, priority
):
    issue, attempt, claim = assessment
    original_status = issue.cluster.status
    receipt = _receipt(attempt, claim, grade)
    args = {
        "job_id": uuid.UUID(claim["attempt_id"]),
        "lease_token": claim["lease_token"],
        "receipt_id": receipt,
    }
    assert severity.publish_severity(**args) == {"status": "completed"}
    assert severity.publish_severity(**args) == {"status": "completed"}
    issue.cluster.refresh_from_db()
    assert issue.cluster.priority == priority
    assert issue.cluster.status == original_status
    assert issue.cluster.severity_source == "llm"
    assert issue.cluster.fix_layer == "Prompt"
    severity.enqueue_severity(issue=issue, attempt=attempt)
    issue.cluster.refresh_from_db()
    assert issue.cluster.severity_assessment_status == "completed"
    attempt.work.scope.refresh_from_db()
    assert attempt.work.scope.reserved_usd == Decimal("0.10")


def test_insufficient_evidence_retains_existing_severity(assessment):
    issue, attempt, claim = assessment
    receipt = _receipt(attempt, claim, "insufficient_evidence", [])
    severity.publish_severity(
        job_id=uuid.UUID(claim["attempt_id"]),
        lease_token=claim["lease_token"],
        receipt_id=receipt,
    )
    issue.cluster.refresh_from_db()
    assert issue.cluster.priority == "medium"
    assert issue.cluster.severity_source == "default"
    assert issue.cluster.severity_assessment_status == "insufficient_evidence"


@pytest.mark.parametrize("layer", sorted(severity.FIX_LAYERS))
def test_fix_layer_persists_and_feed_returns_supported_lowercase(assessment, layer):
    from tracer.queries.feed import _row_from_cluster

    issue, attempt, claim = assessment
    receipt = _receipt(attempt, claim, layer=layer)
    severity.publish_severity(
        job_id=uuid.UUID(claim["attempt_id"]),
        lease_token=claim["lease_token"],
        receipt_id=receipt,
    )
    issue.cluster.refresh_from_db()
    assert issue.cluster.fix_layer == layer.capitalize()
    row = _row_from_cluster(
        issue.cluster, trends=[], users_affected=0, sessions=0, latest_trace_id=None
    )
    assert row.fix_layer == layer


def test_unknown_layer_clears_stale_automatic_layer_without_losing_severity(assessment):
    issue, attempt, claim = assessment
    issue.cluster.fix_layer = "Tools"
    issue.cluster.save(update_fields=["fix_layer"])
    receipt = _receipt(attempt, claim, layer="insufficient_evidence")
    severity.publish_severity(
        job_id=uuid.UUID(claim["attempt_id"]),
        lease_token=claim["lease_token"],
        receipt_id=receipt,
    )
    issue.cluster.refresh_from_db()
    assert issue.cluster.fix_layer is None
    assert issue.cluster.priority == "high"


def test_protected_issue_layer_is_not_overwritten(assessment):
    issue, attempt, claim = assessment
    issue.protected = True
    issue.save(update_fields=["protected"])
    issue.cluster.fix_layer = "Tools"
    issue.cluster.save(update_fields=["fix_layer"])
    receipt = _receipt(attempt, claim)
    severity.publish_severity(
        job_id=uuid.UUID(claim["attempt_id"]),
        lease_token=claim["lease_token"],
        receipt_id=receipt,
    )
    issue.cluster.refresh_from_db()
    assert issue.cluster.fix_layer == "Tools"


@pytest.mark.parametrize("change", ["missing", "invalid", "no_citations", "fabricated"])
def test_fix_layer_validation_is_independent_of_severity(assessment, change):
    _, attempt, claim = assessment
    receipt = _receipt(attempt, claim)
    call = severity.TraceGroupingCall.no_workspace_objects.get(pk=receipt)
    if change == "missing":
        del call.result["fix_layer"]
    elif change == "invalid":
        call.result["fix_layer"]["layer"] = "backend"
    elif change == "no_citations":
        call.result["fix_layer"]["citations"] = []
    else:
        call.result["fix_layer"]["citations"] = [
            {"occurrence_id": "fake", "ref": "fake", "digest": "fake"}
        ]
    with pytest.raises((GroupingControlError, GroupingConflict)):
        severity._validate_result(call.result, claim["snapshot"])


def test_legacy_job_keeps_its_snapshot_and_severity_only_contract(assessment):
    issue, attempt, claim = assessment
    job = TraceGroupingSeverityJob.no_workspace_objects.get(pk=claim["attempt_id"])
    job.policy_version = "feed-severity/v1"
    job.snapshot = severity._snapshot(issue, policy_version=job.policy_version)
    job.snapshot_digest = severity.canonical_snapshot_digest(job.snapshot)
    job.save()
    legacy = {**claim, "policy_version": job.policy_version, "snapshot": job.snapshot}
    receipt = _receipt(attempt, legacy)
    severity.publish_severity(
        job_id=job.id,
        lease_token=claim["lease_token"],
        receipt_id=receipt,
    )
    issue.cluster.refresh_from_db()
    assert issue.cluster.priority == "high"
    assert issue.cluster.fix_layer is None


def test_manual_override_and_stale_revision_cannot_be_overwritten(assessment):
    issue, attempt, claim = assessment
    receipt = _receipt(attempt, claim)

    def manual(cluster):
        cluster.priority, cluster.severity_source = "low", "manual"
        return ["priority", "severity_source"]

    edit_grouping_issue(issue.cluster_id, manual)
    with pytest.raises(GroupingConflict):
        severity.publish_severity(
            job_id=uuid.UUID(claim["attempt_id"]),
            lease_token=claim["lease_token"],
            receipt_id=receipt,
        )
    issue.cluster.refresh_from_db()
    assert issue.cluster.priority == "low"


def test_fabricated_citations_are_rejected(assessment):
    _, attempt, claim = assessment
    receipt = _receipt(
        attempt,
        claim,
        citations=[
            {"occurrence_id": str(uuid.uuid4()), "ref": "report", "digest": "fake"}
        ],
    )
    with pytest.raises(GroupingConflict):
        severity.publish_severity(
            job_id=uuid.UUID(claim["attempt_id"]),
            lease_token=claim["lease_token"],
            receipt_id=receipt,
        )


def test_no_evidence_cannot_be_high(assessment):
    _, attempt, claim = assessment
    receipt = _receipt(attempt, claim, citations=[])
    with pytest.raises(GroupingControlError):
        severity.publish_severity(
            job_id=uuid.UUID(claim["attempt_id"]),
            lease_token=claim["lease_token"],
            receipt_id=receipt,
        )


def test_expired_job_reuses_original_unknown_receipt_without_refund(assessment):
    _, attempt, claim = assessment
    receipt_id = _receipt(attempt, claim)
    TraceGroupingSeverityJob.no_workspace_objects.filter(pk=claim["attempt_id"]).update(
        lease_expires_at=timezone.now() - timedelta(seconds=1)
    )
    retry = severity.claim_severity(worker_id="retry", limit=1)["claims"][0]
    receipt = accounting.reserve_call(
        attempt_id=attempt.id,
        severity_job_id=uuid.UUID(retry["attempt_id"]),
        lease_token=retry["lease_token"],
        request_key=f"severity:{retry['attempt_id']}:test",
        request_digest="sha256:" + "a" * 64,
        max_cost_usd="0.10",
    )
    assert receipt["created"] is False
    assert receipt["receipt_id"] == str(receipt_id)
    assert receipt["result"]["severity"] == "high"


def test_budget_exhaustion_prevents_severity_call(assessment):
    _, attempt, claim = assessment
    with override_settings(ERROR_FEED_GROUPING_PROJECT_BUDGET_USD="0"):
        with pytest.raises(GroupingConflict):
            _receipt(attempt, claim)


def _exhaust_severity_job(claim):
    TraceGroupingSeverityJob.no_workspace_objects.filter(pk=claim["attempt_id"]).update(
        attempt_number=severity.MAX_ATTEMPTS,
        lease_expires_at=timezone.now() - timedelta(seconds=1),
    )
    result = severity.claim_severity(worker_id="exhaust", limit=1)
    assert result["claims"] == []
    return TraceGroupingSeverityJob.no_workspace_objects.get(pk=claim["attempt_id"])


def test_failed_severity_records_reason_and_metrics(assessment):
    issue, _, claim = assessment
    job = _exhaust_severity_job(claim)

    assert job.state == "failed"
    assert job.failure_code == "attempts_exhausted_or_unresolved_receipt"
    issue.cluster.refresh_from_db()
    assert issue.cluster.severity_assessment_status == "failed"
    assert (
        issue.cluster.severity_reason
        == severity.FAILURE_REASONS["attempts_exhausted_or_unresolved_receipt"]
    )
    metrics = severity.severity_pass_metrics(project_id=issue.scope.project_id)
    assert metrics["failed"] == 1
    assert metrics["total_terminal"] == 1
    assert metrics["failure_rate"] == 1.0
    assert metrics["failure_codes"] == {"attempts_exhausted_or_unresolved_receipt": 1}


def test_requeue_failed_severity_preview_apply_and_command(assessment):
    issue, attempt, claim = assessment
    job = _exhaust_severity_job(claim)
    project_id = issue.scope.project_id

    preview = severity.requeue_failed_severity(project_id=project_id, apply=False)
    assert preview["applied"] is False
    assert preview["requeued_count"] == 0
    assert len(preview["jobs"]) == 1
    assert preview["jobs"][0]["eligible"] is True
    assert preview["metrics"]["failure_rate"] == 1.0

    stdout = StringIO()
    call_command(
        "requeue_failed_severity",
        "--project-id",
        str(project_id),
        "--job-id",
        str(job.id),
        "--apply",
        stdout=stdout,
    )
    applied = json.loads(stdout.getvalue())
    assert applied["applied"] is True
    assert applied["requeued_count"] == 1

    job.refresh_from_db()
    issue.cluster.refresh_from_db()
    assert job.state == "pending"
    assert job.attempt_number == 0
    assert job.failure_code == ""
    assert issue.cluster.severity_assessment_status == "pending"
    assert issue.cluster.severity_reason == ""

    reclaimed = severity.claim_severity(worker_id="rerun", limit=1)["claims"][0]
    receipt = _receipt(attempt, reclaimed, "high")
    published = severity.publish_severity(
        job_id=job.id,
        lease_token=reclaimed["lease_token"],
        receipt_id=receipt,
    )
    assert published == {"status": "completed"}
    metrics = severity.severity_pass_metrics(project_id=project_id)
    assert metrics["completed"] == 1
    assert metrics["failed"] == 0
    assert metrics["failure_rate"] == 0.0


def test_requeue_failed_severity_skips_manual_override(assessment):
    issue, _, claim = assessment
    _exhaust_severity_job(claim)
    issue.cluster.severity_source = "manual"
    issue.cluster.save(update_fields=["severity_source"])

    applied = severity.requeue_failed_severity(
        project_id=issue.scope.project_id, apply=True
    )
    assert applied["requeued_count"] == 0
    assert applied["jobs"][0]["eligible"] is False
    assert applied["jobs"][0]["skip_reason"] == "issue_not_current_or_manual"


def test_new_revision_supersedes_unclaimed_jobs_and_stales_old_result(assessment):
    issue, attempt, claim = assessment
    receipt = _receipt(attempt, claim)
    issue.revision += 1
    issue.save(update_fields=["revision"])
    severity.enqueue_severity(issue=issue, attempt=attempt)
    issue.revision += 1
    issue.save(update_fields=["revision"])
    severity.enqueue_severity(issue=issue, attempt=attempt)
    assert (
        TraceGroupingSeverityJob.no_workspace_objects.filter(
            issue=issue, state="pending"
        ).count()
        == 1
    )
    with pytest.raises(GroupingConflict):
        severity.publish_severity(
            job_id=uuid.UUID(claim["attempt_id"]),
            lease_token=claim["lease_token"],
            receipt_id=receipt,
        )


def test_status_edit_requeues_assessment_without_changing_status(assessment):
    issue, _, _ = assessment

    def acknowledge(cluster):
        cluster.status = "acknowledged"
        return ["status"]

    edit_grouping_issue(issue.cluster_id, acknowledge)
    job = TraceGroupingSeverityJob.no_workspace_objects.get(
        issue=issue, state="pending"
    )
    assert job.issue_revision == issue.revision + 1
    issue.cluster.refresh_from_db()
    assert issue.cluster.status == "acknowledged"


def test_changed_evidence_rejected_even_without_membership_change(assessment):
    issue, attempt, claim = assessment
    receipt = _receipt(attempt, claim)
    finding = issue.cluster.investigation_findings.get()
    finding.statement = "Changed source"
    finding.save(update_fields=["statement"])
    with pytest.raises(GroupingConflict):
        severity.publish_severity(
            job_id=uuid.UUID(claim["attempt_id"]),
            lease_token=claim["lease_token"],
            receipt_id=receipt,
        )


def test_oversized_evidence_does_not_fail_grouping_or_change_priority(
    assessment, monkeypatch
):
    issue, _, claim = assessment
    TraceGroupingSeverityJob.no_workspace_objects.filter(pk=claim["attempt_id"]).update(
        lease_expires_at=timezone.now() - timedelta(seconds=1)
    )
    monkeypatch.setattr(severity, "MAX_INPUT_BYTES", 1)
    assert severity.claim_severity(worker_id="retry", limit=1) == {"claims": []}
    issue.cluster.refresh_from_db()
    assert issue.cluster.priority == "medium"
    assert issue.cluster.severity_assessment_status == "failed"


@pytest.mark.django_db(transaction=True)
def test_severity_migration_roundtrip_on_isolated_test_schema():
    from django.db import connection
    from django.db.migrations.loader import MigrationLoader

    with override_settings(MIGRATION_MODULES={}):
        loader = MigrationLoader(connection)
    migration = loader.get_migration("tracer", "0106_grouping_severity")
    before = loader.project_state([("tracer", "0105_tracegroupingattempt_and_more")])
    # pytest --nomigrations builds the current model schema. Exercise the actual
    # new migration backwards and forwards, not just model-created tables.
    with connection.schema_editor() as editor:
        migration.unapply(before, editor)
    with connection.schema_editor() as editor:
        migration.apply(before, editor)
    assert (
        "tracer_trace_grouping_severity_job" in connection.introspection.table_names()
    )
