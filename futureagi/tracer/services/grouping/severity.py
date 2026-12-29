"""Revision-fenced Feed severity and fix-layer assessment; never changes memberships.

Severity pipeline contract:
- Inputs: up to ``MAX_MEMBERS`` (5) non-deleted, completed findings for the
  issue (prototype occurrences first, then UUID order), bounded by
  ``MAX_INPUT_BYTES`` (200 KB), plus linked requirements and non-companion
  evidence snippets.
- Severity scale (``TraceErrorGroup.priority`` / ``combined_impact``):
  - ``critical`` -> priority ``urgent``, impact ``HIGH``: severe user-facing or
    data-integrity failure backed by cited evidence.
  - ``high`` -> priority ``high``, impact ``HIGH``: major functional failure
    backed by cited evidence.
  - ``medium`` -> priority ``medium``, impact ``MEDIUM``: moderate or partial
    degradation backed by cited evidence.
  - ``low`` -> priority ``low``, impact ``LOW``: minor issue backed by cited
    evidence.
  - ``insufficient_evidence`` -> retains existing priority/source and marks
    ``severity_assessment_status="insufficient_evidence"``.
- Fix-layer scale: ``prompt``, ``tools``, ``orchestration``, ``guardrails``,
  ``data``, ``memory``, or ``insufficient_evidence`` (clears stale automatic
  layer unless the issue is protected).
- Retries & failure handling: ``claim_severity`` retries up to ``MAX_ATTEMPTS``
  (3) leases of ``LEASE_SECONDS`` (180s). On terminal failure it records
  ``job.failure_code`` and writes a human-readable ``severity_reason`` onto
  ``TraceErrorGroup``. Failed jobs can be previewed and requeued without
  redoing investigation or clustering via ``requeue_failed_severity`` or the
  ``requeue_failed_severity`` management command.
"""

import json
import secrets
import uuid
from collections.abc import Callable
from datetime import timedelta

import structlog
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from tracer.constants.grouping_versions import SEVERITY_POLICY_VERSION
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.models.trace_grouping import (
    TraceGroupingAttempt,
    TraceGroupingCall,
    TraceGroupingIssueState,
    TraceGroupingScope,
    TraceGroupingSeverityJob,
)
from tracer.models.trace_investigation import TraceInvestigationFinding
from tracer.queries.grouping import (
    GroupingSnapshotError,
    canonical_snapshot_digest,
    export_grouping_snapshot,
)
from tracer.services.grouping.control import (
    GroupingConflict,
    GroupingControlError,
    GroupingNotFound,
    _eligible_project,
    _token_hash,
)

MAX_MEMBERS = 5
MAX_INPUT_BYTES = 200_000
LEASE_SECONDS = 180
MAX_ATTEMPTS = 3
FIX_LAYERS = {"prompt", "tools", "orchestration", "guardrails", "data", "memory"}
FAILURE_REASONS = {
    "attempts_exhausted_or_unresolved_receipt": (
        "Severity assessment failed after maximum retry attempts "
        "without a settled receipt."
    ),
    "evidence_unavailable_or_oversized": (
        "Severity assessment could not run because issue evidence "
        "was empty or exceeded the size bound."
    ),
}

logger = structlog.get_logger(__name__)


def account_call(
    *, job_id: uuid.UUID, accounting_operation: Callable, data: dict
) -> dict:
    attempt_id = (
        TraceGroupingSeverityJob.no_workspace_objects.filter(pk=job_id)
        .values_list("source_attempt_id", flat=True)
        .first()
    )
    if attempt_id is None:
        raise GroupingNotFound("severity job not found")
    return accounting_operation(attempt_id=attempt_id, severity_job_id=job_id, **data)


def enqueue_severity(
    *, issue: TraceGroupingIssueState, attempt: TraceGroupingAttempt
) -> None:
    """Called under the scope lock; fence superseded revisions and policies."""
    cluster = issue.cluster
    if issue.retired or issue.dirty or cluster.severity_source == "manual":
        return
    now = timezone.now()
    TraceGroupingSeverityJob.no_workspace_objects.filter(
        issue=issue, state__in=["pending", "running"]
    ).exclude(
        issue_revision=issue.revision, policy_version=SEVERITY_POLICY_VERSION
    ).update(state="superseded", updated_at=now)
    job, _ = TraceGroupingSeverityJob.no_workspace_objects.get_or_create(
        issue=issue,
        issue_revision=issue.revision,
        policy_version=SEVERITY_POLICY_VERSION,
        defaults={"source_attempt": attempt, "not_before": now + timedelta(seconds=10)},
    )
    cluster.severity_assessment_status = job.state
    cluster.save(update_fields=["severity_assessment_status", "updated_at"])


def reconcile_severity_after_deprojection(
    *, issue: TraceGroupingIssueState, now=None
) -> None:
    """Keep severity assessment progressing after deprojection bumps revision."""
    now = now or timezone.now()
    open_jobs = list(
        TraceGroupingSeverityJob.no_workspace_objects.select_related("source_attempt")
        .filter(issue=issue, state__in=["pending", "running"])
        .order_by("-created_at")
    )
    if not open_jobs:
        return
    TraceGroupingSeverityJob.no_workspace_objects.filter(
        id__in=[job.id for job in open_jobs]
    ).update(state="superseded", updated_at=now)
    cluster = issue.cluster
    if issue.retired or issue.dirty or cluster.severity_source == "manual":
        if (
            cluster.severity_source != "manual"
            and cluster.severity_assessment_status in {"pending", "running"}
        ):
            cluster.severity_assessment_status = "superseded"
            cluster.save(update_fields=["severity_assessment_status", "updated_at"])
        return
    enqueue_severity(issue=issue, attempt=open_jobs[0].source_attempt)


def _snapshot(
    issue: TraceGroupingIssueState, *, policy_version: str = SEVERITY_POLICY_VERSION
) -> dict:
    """Prototype-first deterministic sample, plus oldest members; no text truncation.

    Counts and selection scope are disclosed. Whole linked evidence packets are
    retained; an oversized packet fails assessment, not issue publication.
    """
    members = TraceInvestigationFinding.no_workspace_objects.filter(
        cluster=issue.cluster,
        report__is_current=True,
        report__deleted=False,
        report__project_id=issue.scope.project_id,
        report__organization_id=issue.scope.organization_id,
        report__workspace_id=issue.scope.workspace_id,
        report__execution_status="completed",
    ).select_related("report")
    chosen = list(
        members.filter(id__in=issue.prototype_occurrence_ids).order_by("id")[
            :MAX_MEMBERS
        ]
    )
    chosen += list(
        members.exclude(id__in=[row.id for row in chosen]).order_by("id")[
            : MAX_MEMBERS - len(chosen)
        ]
    )
    from tracer.services.grouping.publish import _finding_evidence

    reports, rows = {}, []
    for member in chosen:
        key = str(member.report_id)
        if key not in reports:
            reports[key] = export_grouping_snapshot(report=member.report)
        snapshot = reports[key]
        finding = next(
            row
            for row in snapshot["report"]["findings"]
            if row["finding_id"] == member.finding_id
        )
        rows.append(
            {
                "occurrence_id": str(member.id),
                "report_id": key,
                "evidence_digest": member.report.evidence_digest,
                "outcome": member.report.outcome,
                "coverage": snapshot["report"]["coverage"],
                "missing_fields": snapshot["report"]["missing_fields"],
                "finding": finding,
                "linked_requirements": [
                    check
                    for check in snapshot["report"]["requirement_checks"]
                    if check["requirement_id"] == finding["requirement_id"]
                ],
                "evidence": [
                    {"ref": ref, "text": text, "digest": digest}
                    for ref, (text, digest) in _finding_evidence(
                        snapshot, str(member.id)
                    ).items()
                    if not ref.startswith("companion:")
                ],
            }
        )
    value = {
        "policy_version": policy_version,
        "issue_id": str(issue.cluster_id),
        "issue_revision": issue.revision,
        "mechanism": issue.mechanism,
        "member_count": members.count(),
        "trace_count": members.values("report__trace_id").distinct().count(),
        "selection": "prototype-first-then-UUID; maximum five; unsampled members not assessed",
        "members": rows,
    }
    if (
        not rows
        or len(json.dumps(value, ensure_ascii=False).encode()) > MAX_INPUT_BYTES
    ):
        raise GroupingSnapshotError("severity evidence is empty or exceeds bound")
    return value


def _issue_eligible_for_severity(issue: TraceGroupingIssueState) -> bool:
    return (
        not issue.retired
        and not issue.dirty
        and not issue.deleted
        and not issue.cluster.deleted
        and not issue.scope.deleted
        and issue.cluster.severity_source != "manual"
        and _eligible_project(
            issue.scope.project_id,
            simulation=issue.cluster.target_type == "simulation",
        )
    )


def _current(job: TraceGroupingSeverityJob) -> bool:
    return job.issue.revision == job.issue_revision and _issue_eligible_for_severity(
        job.issue
    )


def claim_severity(*, worker_id: str, limit: int) -> dict:
    if not worker_id or not 1 <= limit <= 10:
        raise GroupingControlError("invalid severity claim")
    now, claims = timezone.now(), []
    ids = list(
        TraceGroupingSeverityJob.no_workspace_objects.filter(
            Q(state="pending", not_before__lte=now)
            | Q(state="running", lease_expires_at__lte=now)
        )
        .order_by("not_before")
        .values_list("id", "issue__scope_id")[: limit * 4]
    )
    for job_id, scope_id in ids:
        with transaction.atomic():
            if (
                not TraceGroupingScope.no_workspace_objects.select_for_update(
                    skip_locked=True
                )
                .filter(pk=scope_id)
                .first()
            ):
                continue
            job = (
                TraceGroupingSeverityJob.no_workspace_objects.select_for_update(
                    skip_locked=True, of=("self",)
                )
                .select_related("issue__cluster", "issue__scope", "source_attempt")
                .filter(pk=job_id)
                .first()
            )
            if job is None or job.state not in {"pending", "running"}:
                continue
            if job.state == "running" and job.lease_expires_at > now:
                continue
            if not _current(job):
                job.state = "superseded"
                job.save()
                if (
                    job.issue.revision != job.issue_revision
                    and _issue_eligible_for_severity(job.issue)
                ):
                    enqueue_severity(issue=job.issue, attempt=job.source_attempt)
                elif (
                    job.issue.retired
                    and job.issue.cluster.severity_source != "manual"
                    and job.issue.cluster.severity_assessment_status
                    in {"pending", "running"}
                ):
                    TraceErrorGroup.no_workspace_objects.filter(
                        pk=job.issue.cluster_id,
                        severity_source__in=["default", "llm"],
                    ).update(severity_assessment_status="superseded")
                continue
            elif job.attempt_number >= MAX_ATTEMPTS:
                job.state = "failed"
                job.failure_code = "attempts_exhausted_or_unresolved_receipt"
                TraceErrorGroup.no_workspace_objects.filter(
                    pk=job.issue.cluster_id, severity_source__in=["default", "llm"]
                ).update(
                    severity_assessment_status="failed",
                    severity_reason=FAILURE_REASONS[job.failure_code],
                )
                logger.warning(
                    "severity_job_failed",
                    job_id=str(job.id),
                    issue_id=str(job.issue_id),
                    cluster_id=str(job.issue.cluster_id),
                    project_id=str(job.issue.scope.project_id),
                    failure_code=job.failure_code,
                    attempt_number=job.attempt_number,
                )
            else:
                try:
                    snapshot = _snapshot(job.issue, policy_version=job.policy_version)
                except GroupingSnapshotError:
                    job.state, job.failure_code = (
                        "failed",
                        "evidence_unavailable_or_oversized",
                    )
                    TraceErrorGroup.no_workspace_objects.filter(
                        pk=job.issue.cluster_id, severity_source__in=["default", "llm"]
                    ).update(
                        severity_assessment_status="failed",
                        severity_reason=FAILURE_REASONS[job.failure_code],
                    )
                    logger.warning(
                        "severity_job_failed",
                        job_id=str(job.id),
                        issue_id=str(job.issue_id),
                        cluster_id=str(job.issue.cluster_id),
                        project_id=str(job.issue.scope.project_id),
                        failure_code=job.failure_code,
                        attempt_number=job.attempt_number,
                    )
                else:
                    digest = canonical_snapshot_digest(snapshot)
                    if job.snapshot_digest and job.snapshot_digest != digest:
                        job.state = "superseded"
                    else:
                        token = secrets.token_urlsafe(32)
                        job.snapshot, job.snapshot_digest = snapshot, digest
                        job.state = "running"
                        job.attempt_number += 1
                        job.lease_token_digest = _token_hash(token)
                        job.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
                        claims.append(
                            {
                                "attempt_id": str(job.id),
                                "organization_id": str(job.issue.scope.organization_id),
                                "organization_name": (
                                    job.issue.scope.organization.display_name
                                    or job.issue.scope.organization.name
                                ),
                                "project_id": str(job.issue.scope.project_id),
                                "project_name": job.issue.scope.project.name,
                                "lease_token": token,
                                "snapshot": snapshot,
                                "snapshot_digest": digest,
                                "candidate_digest": digest,
                                "registry_revision": job.issue_revision,
                                "policy_version": job.policy_version,
                            }
                        )
            job.save()
        if len(claims) >= limit:
            break
    return {"claims": claims}


def lock_severity(
    *, job_id: uuid.UUID, lease_token: str, settlement: bool = False
) -> tuple:
    """Same scope-first lock order as grouping and human edits."""
    reference = (
        TraceGroupingSeverityJob.no_workspace_objects.filter(pk=job_id)
        .values("issue__scope_id")
        .first()
    )
    if reference is None:
        raise GroupingNotFound("severity job not found")
    scope = TraceGroupingScope.no_workspace_objects.select_for_update().get(
        pk=reference["issue__scope_id"]
    )
    job = (
        TraceGroupingSeverityJob.no_workspace_objects.select_for_update(of=("self",))
        .select_related("issue__cluster", "issue__scope", "source_attempt__work")
        .get(pk=job_id)
    )
    if not secrets.compare_digest(job.lease_token_digest, _token_hash(lease_token)):
        raise GroupingNotFound("severity job not found")
    if not settlement and (
        job.state != "running"
        or job.lease_expires_at <= timezone.now()
        or not _current(job)
    ):
        raise GroupingConflict("severity lease or issue revision is stale")
    return scope, job


def severity_accounting_authority(
    *, job_id: uuid.UUID, lease_token: str, settlement: bool = False
) -> tuple:
    scope, job = lock_severity(
        job_id=job_id, lease_token=lease_token, settlement=settlement
    )
    return scope, job.source_attempt


def renew_severity(*, job_id: uuid.UUID, lease_token: str, action: str) -> dict:
    if action != "renew":
        raise GroupingControlError("invalid severity action")
    with transaction.atomic():
        _, job = lock_severity(job_id=job_id, lease_token=lease_token)
        job.lease_expires_at = timezone.now() + timedelta(seconds=LEASE_SECONDS)
        job.save(update_fields=["lease_expires_at", "updated_at"])
    return {"status": "running"}


def _validate_result(result: object, snapshot: dict) -> dict:
    version = snapshot["policy_version"]
    if version not in {"feed-severity/v1", SEVERITY_POLICY_VERSION}:
        raise GroupingControlError("unsupported assessment policy")
    expected = {"severity", "reason", "citations"}
    if version == SEVERITY_POLICY_VERSION:
        expected.add("fix_layer")
    if not isinstance(result, dict) or set(result) != expected:
        raise GroupingControlError("invalid severity result")
    if not isinstance(result["severity"], str) or result["severity"] not in {
        "critical",
        "high",
        "medium",
        "low",
        "insufficient_evidence",
    }:
        raise GroupingControlError("invalid severity grade")
    if not isinstance(result["reason"], str) or not 1 <= len(result["reason"]) <= 2000:
        raise GroupingControlError("invalid severity reason")
    _validate_citations(result["citations"], snapshot)
    if result["severity"] != "insufficient_evidence" and not result["citations"]:
        raise GroupingControlError("severity requires evidence")
    if version == SEVERITY_POLICY_VERSION:
        layer = result["fix_layer"]
        if not isinstance(layer, dict) or set(layer) != {
            "layer",
            "reason",
            "citations",
        }:
            raise GroupingControlError("invalid fix-layer assessment")
        if not isinstance(layer["layer"], str) or layer["layer"] not in (
            FIX_LAYERS | {"insufficient_evidence"}
        ):
            raise GroupingControlError("invalid fix layer")
        if (
            not isinstance(layer["reason"], str)
            or not 1 <= len(layer["reason"]) <= 2000
        ):
            raise GroupingControlError("invalid fix-layer reason")
        _validate_citations(layer["citations"], snapshot)
        if layer["layer"] != "insufficient_evidence" and not layer["citations"]:
            raise GroupingControlError("fix layer requires evidence")
    return result


def _validate_citations(citations: object, snapshot: dict) -> None:
    if not isinstance(citations, list) or len(citations) > 30:
        raise GroupingControlError("invalid severity citations")
    allowed = {
        (row["occurrence_id"], ev["ref"]): ev["digest"]
        for row in snapshot["members"]
        for ev in row["evidence"]
    }
    for citation in citations:
        if not isinstance(citation, dict) or set(citation) != {
            "occurrence_id",
            "ref",
            "digest",
        }:
            raise GroupingControlError("invalid severity citation")
        if (
            not all(isinstance(value, str) for value in citation.values())
            or allowed.get((citation["occurrence_id"], citation["ref"]))
            != citation["digest"]
        ):
            raise GroupingConflict("severity citation is not in assessed evidence")


def publish_severity(
    *, job_id: uuid.UUID, lease_token: str, receipt_id: uuid.UUID
) -> dict:
    with transaction.atomic():
        scope, job = lock_severity(
            job_id=job_id, lease_token=lease_token, settlement=True
        )
        if (
            job.state in {"completed", "insufficient_evidence"}
            and job.receipt_id == receipt_id
        ):
            return {"status": job.state}
        if (
            not _current(job)
            or job.state != "running"
            or job.lease_expires_at <= timezone.now()
        ):
            raise GroupingConflict("severity result is stale")
        if (
            canonical_snapshot_digest(
                _snapshot(job.issue, policy_version=job.policy_version)
            )
            != job.snapshot_digest
        ):
            raise GroupingConflict("severity source evidence changed")
        call = TraceGroupingCall.no_workspace_objects.filter(
            pk=receipt_id,
            scope=scope,
            attempt=job.source_attempt,
            request_key__startswith=f"severity:{job.id}:",
            status__in=["settled", "unknown"],
        ).first()
        if call is None:
            raise GroupingConflict("severity requires its own durable receipt")
        result = _validate_result(call.result, job.snapshot)
        grade = result["severity"]
        job.result, job.receipt = result, call
        job.state = (
            "insufficient_evidence" if grade == "insufficient_evidence" else "completed"
        )
        job.save(update_fields=["result", "receipt", "state", "updated_at"])
        cluster = TraceErrorGroup.no_workspace_objects.select_for_update().get(
            pk=job.issue.cluster_id
        )
        from tracer.services.feed_alerts.events import (
            issue_snapshot,
            record_issue_event,
        )

        alert_before = issue_snapshot(cluster)
        cluster.severity_assessment_status = job.state
        cluster.severity_reason = result["reason"]
        fields = ["severity_assessment_status", "severity_reason", "updated_at"]
        if job.policy_version == SEVERITY_POLICY_VERSION and not job.issue.protected:
            layer = result["fix_layer"]["layer"]
            # Clear stale automatic recommendations when current evidence is
            # inconclusive. Keep the reason/citations in the versioned job result.
            cluster.fix_layer = (
                None if layer == "insufficient_evidence" else layer.capitalize()
            )
            fields.append("fix_layer")
        if grade != "insufficient_evidence":
            cluster.priority = "urgent" if grade == "critical" else grade
            cluster.combined_impact = (
                "HIGH" if grade in {"critical", "high"} else grade.upper()
            )
            cluster.severity_source = "llm"
            fields += ["priority", "combined_impact", "severity_source"]
        cluster.save(update_fields=fields)
        record_issue_event(
            cluster=cluster,
            before=alert_before,
            source_key=f"severity:{job.id}:{job.issue_revision}",
        )
        logger.info(
            "severity_job_completed",
            job_id=str(job.id),
            issue_id=str(job.issue_id),
            cluster_id=str(job.issue.cluster_id),
            project_id=str(job.issue.scope.project_id),
            status=job.state,
            severity=grade,
        )
        return {"status": job.state}


def severity_pass_metrics(*, project_id: uuid.UUID | None = None) -> dict:
    """Summarize severity job states and terminal failure rate."""
    qs = TraceGroupingSeverityJob.no_workspace_objects.all()
    if project_id is not None:
        qs = qs.filter(issue__scope__project_id=project_id)
    state_counts = {
        row["state"]: row["count"]
        for row in qs.values("state").annotate(count=Count("id"))
    }
    failure_codes = {
        row["failure_code"] or "unknown": row["count"]
        for row in qs.filter(state="failed")
        .values("failure_code")
        .annotate(count=Count("id"))
    }
    completed = state_counts.get("completed", 0)
    insufficient = state_counts.get("insufficient_evidence", 0)
    failed = state_counts.get("failed", 0)
    total_terminal = completed + insufficient + failed
    failure_rate = round(failed / total_terminal, 4) if total_terminal else 0.0
    return {
        "completed": completed,
        "insufficient_evidence": insufficient,
        "failed": failed,
        "pending": state_counts.get("pending", 0),
        "running": state_counts.get("running", 0),
        "superseded": state_counts.get("superseded", 0),
        "total_terminal": total_terminal,
        "failure_rate": failure_rate,
        "failure_codes": failure_codes,
    }


def requeue_failed_severity(
    *,
    project_id: uuid.UUID,
    apply: bool = False,
    job_ids: list[uuid.UUID] | None = None,
    limit: int = 50,
) -> dict:
    """Preview or requeue failed severity jobs without redoing investigation."""
    if not 1 <= limit <= 100:
        raise ValueError("limit 1-100 required")
    if job_ids and (
        len(job_ids) > limit or len(set(map(str, job_ids))) != len(job_ids)
    ):
        raise ValueError("explicit job IDs must be unique and within the limit")
    now = timezone.now()
    with transaction.atomic():
        scope = TraceGroupingScope.no_workspace_objects.select_for_update().get(
            project_id=project_id
        )
        query = (
            TraceGroupingSeverityJob.no_workspace_objects.select_for_update(
                of=("self",)
            )
            .select_related("issue__cluster", "issue__scope")
            .filter(issue__scope=scope, state="failed")
        )
        if job_ids:
            query = query.filter(id__in=job_ids)
        jobs = list(query.order_by("id")[:limit])
        if apply and job_ids and {str(j.id) for j in jobs} != set(map(str, job_ids)):
            raise GroupingConflict(
                "Reviewed severity job is no longer failed in this project"
            )
        results = []
        requeued_count = 0
        for job in jobs:
            prior_failure_code = job.failure_code
            eligible = _current(job)
            skip_reason = None if eligible else "issue_not_current_or_manual"
            if apply and eligible:
                job.state = "pending"
                job.attempt_number = 0
                job.failure_code = ""
                job.lease_token_digest = ""
                job.lease_expires_at = None
                job.snapshot = {}
                job.snapshot_digest = ""
                job.not_before = now
                job.save(
                    update_fields=[
                        "state",
                        "attempt_number",
                        "failure_code",
                        "lease_token_digest",
                        "lease_expires_at",
                        "snapshot",
                        "snapshot_digest",
                        "not_before",
                        "updated_at",
                    ]
                )
                TraceErrorGroup.no_workspace_objects.filter(
                    pk=job.issue.cluster_id, severity_source__in=["default", "llm"]
                ).update(severity_assessment_status="pending", severity_reason="")
                requeued_count += 1
                logger.info(
                    "severity_job_requeued",
                    job_id=str(job.id),
                    issue_id=str(job.issue_id),
                    cluster_id=str(job.issue.cluster_id),
                    project_id=str(project_id),
                )
            results.append(
                {
                    "job_id": str(job.id),
                    "issue_id": str(job.issue_id),
                    "cluster_id": str(job.issue.cluster_id),
                    "issue_revision": job.issue_revision,
                    "failure_code": prior_failure_code,
                    "eligible": eligible,
                    "skip_reason": skip_reason,
                }
            )
    return {
        "project_id": str(project_id),
        "applied": apply,
        "requeued_count": requeued_count,
        "jobs": results,
        "metrics": severity_pass_metrics(project_id=project_id),
    }
