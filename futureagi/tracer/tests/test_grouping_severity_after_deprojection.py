"""Tests for severity reconciliation after report deprojection."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tracer.services.grouping import severity


def _make_issue(*, retired: bool = False, severity_source: str = "default"):
    cluster = SimpleNamespace(
        id=uuid.uuid4(),
        deleted=False,
        severity_source=severity_source,
        severity_assessment_status="pending",
        target_type="trace",
        save=MagicMock(),
    )
    scope = SimpleNamespace(
        id=uuid.uuid4(),
        deleted=False,
        project_id=uuid.uuid4(),
    )
    return SimpleNamespace(
        id=uuid.uuid4(),
        cluster=cluster,
        cluster_id=cluster.id,
        scope=scope,
        scope_id=scope.id,
        retired=retired,
        dirty=False,
        deleted=False,
        revision=2,
    )


def test_reconcile_reenqueues_severity_for_live_issue():
    issue = _make_issue(retired=False)
    attempt = SimpleNamespace(id=uuid.uuid4())
    open_job = SimpleNamespace(id=uuid.uuid4(), source_attempt=attempt)
    now = datetime(2026, 12, 26, tzinfo=UTC)

    select_qs = MagicMock()
    select_qs.filter.return_value.order_by.return_value = [open_job]
    update_qs = MagicMock()

    with (
        patch.object(
            severity.TraceGroupingSeverityJob.no_workspace_objects,
            "select_related",
            return_value=select_qs,
        ),
        patch.object(
            severity.TraceGroupingSeverityJob.no_workspace_objects,
            "filter",
            return_value=update_qs,
        ) as mock_filter,
        patch.object(severity, "enqueue_severity") as mock_enqueue,
    ):
        severity.reconcile_severity_after_deprojection(issue=issue, now=now)

    mock_filter.assert_called_once_with(id__in=[open_job.id])
    update_qs.update.assert_called_once_with(state="superseded", updated_at=now)
    mock_enqueue.assert_called_once_with(issue=issue, attempt=attempt)


def test_reconcile_marks_retired_cluster_superseded_without_reenqueue():
    issue = _make_issue(retired=True)
    open_job = SimpleNamespace(id=uuid.uuid4(), source_attempt=SimpleNamespace())
    now = datetime(2026, 12, 26, tzinfo=UTC)

    select_qs = MagicMock()
    select_qs.filter.return_value.order_by.return_value = [open_job]
    update_qs = MagicMock()

    with (
        patch.object(
            severity.TraceGroupingSeverityJob.no_workspace_objects,
            "select_related",
            return_value=select_qs,
        ),
        patch.object(
            severity.TraceGroupingSeverityJob.no_workspace_objects,
            "filter",
            return_value=update_qs,
        ),
        patch.object(severity, "enqueue_severity") as mock_enqueue,
    ):
        severity.reconcile_severity_after_deprojection(issue=issue, now=now)

    assert issue.cluster.severity_assessment_status == "superseded"
    issue.cluster.save.assert_called_once_with(
        update_fields=["severity_assessment_status", "updated_at"]
    )
    mock_enqueue.assert_not_called()


def test_reconcile_skips_when_no_open_jobs():
    issue = _make_issue(retired=False)
    select_qs = MagicMock()
    select_qs.filter.return_value.order_by.return_value = []

    with (
        patch.object(
            severity.TraceGroupingSeverityJob.no_workspace_objects,
            "select_related",
            return_value=select_qs,
        ),
        patch.object(severity, "enqueue_severity") as mock_enqueue,
    ):
        severity.reconcile_severity_after_deprojection(issue=issue)

    mock_enqueue.assert_not_called()
    issue.cluster.save.assert_not_called()


def test_reconcile_respects_manual_severity_override():
    issue = _make_issue(retired=True, severity_source="manual")
    open_job = SimpleNamespace(id=uuid.uuid4(), source_attempt=SimpleNamespace())

    select_qs = MagicMock()
    select_qs.filter.return_value.order_by.return_value = [open_job]
    update_qs = MagicMock()

    with (
        patch.object(
            severity.TraceGroupingSeverityJob.no_workspace_objects,
            "select_related",
            return_value=select_qs,
        ),
        patch.object(
            severity.TraceGroupingSeverityJob.no_workspace_objects,
            "filter",
            return_value=update_qs,
        ),
        patch.object(severity, "enqueue_severity") as mock_enqueue,
    ):
        severity.reconcile_severity_after_deprojection(issue=issue)

    assert issue.cluster.severity_assessment_status == "pending"
    issue.cluster.save.assert_not_called()
    mock_enqueue.assert_not_called()


def test_claim_severity_reenqueues_revision_stale_job_for_live_issue():
    issue = _make_issue(retired=False)
    attempt = SimpleNamespace(id=uuid.uuid4())
    stale_job = SimpleNamespace(
        id=uuid.uuid4(),
        issue=issue,
        issue_revision=1,
        state="pending",
        lease_expires_at=None,
        source_attempt=attempt,
        save=MagicMock(),
    )

    candidate_qs = MagicMock()
    candidate_qs.order_by.return_value.values_list.return_value = [
        (stale_job.id, issue.scope_id)
    ]
    scope_qs = MagicMock()
    scope_qs.filter.return_value.first.return_value = issue.scope
    job_qs = MagicMock()
    job_qs.select_related.return_value.filter.return_value.first.return_value = (
        stale_job
    )

    with (
        patch.object(
            severity.TraceGroupingSeverityJob.no_workspace_objects,
            "filter",
            return_value=candidate_qs,
        ),
        patch.object(
            severity.TraceGroupingScope.no_workspace_objects,
            "select_for_update",
            return_value=scope_qs,
        ),
        patch.object(
            severity.TraceGroupingSeverityJob.no_workspace_objects,
            "select_for_update",
            return_value=job_qs,
        ),
        patch.object(severity.transaction, "atomic", return_value=nullcontext()),
        patch.object(severity, "_eligible_project", return_value=True),
        patch.object(severity, "enqueue_severity") as mock_enqueue,
    ):
        result = severity.claim_severity(worker_id="worker-1", limit=1)

    assert result == {"claims": []}
    assert stale_job.state == "superseded"
    stale_job.save.assert_called_once_with()
    mock_enqueue.assert_called_once_with(issue=issue, attempt=attempt)
