"""Regression tests for FeedIssueStatus.REOPENED lifecycle, stickiness, filters, stats, and alerts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone

from tracer.constants.grouping_versions import SAMPLED_GROUPING_POLICY_VERSION
from tracer.models.feed_alert import (
    ErrorFeedAlertRule,
    ErrorFeedIssueEvent,
    FeedAlertTrigger,
)
from tracer.models.trace_error_analysis import (
    ClusterSource,
    FeedIssueStatus,
    TraceErrorGroup,
)
from tracer.models.trace_grouping import (
    TraceGroupingAttempt,
    TraceGroupingCall,
    TraceGroupingScope,
    TraceGroupingWork,
)
from tracer.queries import eval_clustering, scan_clustering
from tracer.queries import feed as feed_queries
from tracer.serializers.feed import (
    FeedListQuerySerializer,
    FeedListRowSerializer,
    FeedStatsSerializer,
    FeedUpdateBodySerializer,
)
from tracer.services import feed_escalation
from tracer.services.feed_alerts.events import _matches
from tracer.services.feed_alerts.rules import _validate_filters
from tracer.services.feed_escalation_policy import Counts, Policy, evaluate
from tracer.services.grouping import context
from tracer.services.grouping.control import claim_grouping_work
from tracer.services.grouping.publish import (
    _assign,
    _new_issue,
    _text_digest,
    publish_grouping,
)
from tracer.tests.test_grouping_runtime import (
    FakeFeatureStore,
    _prepare_runtime,
    nearest_to,
)

pytestmark = pytest.mark.django_db

T = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
LIST_URL = "/tracer/feed/issues/"
STATS_URL = "/tracer/feed/issues/stats/"


@pytest.fixture
def entitled(monkeypatch):
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)


def _attach_sampled_occurrence(
    observe_project,
    monkeypatch,
    *,
    scope: TraceGroupingScope,
    issue,
    prototype,
    mechanism: dict,
    identity: str,
    idempotency_key: str,
):
    """Attach a fresh sampled occurrence to ``issue`` via the real publish path."""
    TraceGroupingWork.no_workspace_objects.filter(scope=scope).update(state="completed")
    report = _prepare_runtime(observe_project, monkeypatch, identity=identity)
    finding = report.findings.get()

    class Candidates(FakeFeatureStore):
        candidate_occurrences = nearest_to([str(prototype.id)])

    monkeypatch.setattr(context, "GroupingFeatureStore", Candidates)
    claim = claim_grouping_work(worker_id=identity, limit=1)["claims"][0]
    citations = [
        {
            "occurrence_id": str(row.id),
            "evidence_id": "report",
            "evidence_digest": _text_digest(row.statement),
            "quote": row.statement[:24],
        }
        for row in [prototype, finding]
    ]
    raw = {
        "target_issue_id": str(issue.cluster_id),
        "member_ids": [str(finding.id)],
        **mechanism,
        "predicted_observations": ["Requested and executed amounts differ"],
        "citations": [
            {
                "finding_id": item["occurrence_id"],
                **{key: value for key, value in item.items() if key != "occurrence_id"},
            }
            for item in citations
        ],
        "contradictions": [],
        "alternatives": ["Recognition failure"],
        "missing_evidence": [],
    }
    attempt = TraceGroupingAttempt.no_workspace_objects.get(pk=claim["attempt_id"])
    receipt = TraceGroupingCall.no_workspace_objects.create(
        scope=scope,
        work=attempt.work,
        attempt=attempt,
        request_key=idempotency_key,
        request_digest="sha256:" + "b" * 64,
        status="settled",
        max_cost_usd=Decimal("0.01"),
        cost_usd=Decimal("0.001"),
        result={"groups": [raw], "deferred": []},
    )
    payload = {
        "attempt_id": attempt.pk,
        "lease_token": claim["lease_token"],
        "idempotency_key": idempotency_key,
        "snapshot_digest": claim["snapshot_digest"],
        "registry_revision": claim["registry_revision"],
        "receipt_ids": [str(receipt.pk)],
        "commands": [
            {
                "type": "attach",
                "issue_id": str(issue.cluster_id),
                "expected_issue_revision": issue.revision,
                "occurrence_ids": [str(finding.pk)],
                "citations": citations,
                "admission": {
                    "primary_receipt_id": str(receipt.pk),
                    "group_index": 0,
                    "repair_receipt_id": None,
                },
            }
        ],
    }
    result = publish_grouping(**payload)
    issue.refresh_from_db()
    issue.cluster.refresh_from_db()
    return result, finding


@override_settings(
    ERROR_FEED_GROUPING_ENABLED=True,
    ERROR_FEED_GROUPING_ALL_PROJECTS=True,
    ERROR_FEED_GROUPING_DEBOUNCE_SECONDS=0,
    ERROR_FEED_GROUPING_PROJECT_BUDGET_USD="10",
    ERROR_FEED_GROUPING_WORK_BUDGET_USD="10",
    ERROR_FEED_GROUPING_TENANT_BUDGET_USD="10",
)
def test_resolved_to_reopened_and_sticky_on_subsequent_occurrences(
    observe_project, user, monkeypatch
):
    old = _prepare_runtime(observe_project, monkeypatch, identity="reopen-initial")
    scope = TraceGroupingScope.no_workspace_objects.get(project=observe_project)
    scope.policy_version = SAMPLED_GROUPING_POLICY_VERSION
    scope.save(update_fields=["policy_version", "updated_at"])

    mechanism = {
        "title": "Refund uses the wrong amount",
        "mechanism": "Incorrect refund amount",
        "fix_hypothesis": "Refund the requested amount",
        "falsifier": "Correct amount refunded",
    }
    first = old.findings.get()
    issue = _new_issue(scope, mechanism, [str(first.id)])
    _assign(first, issue, scope)

    resolved_at = timezone.now() - timedelta(hours=2)
    issue.cluster.status = FeedIssueStatus.RESOLVED
    issue.cluster.status_origin = "manual"
    issue.cluster.status_revision = 1
    issue.cluster.status_changed_at = resolved_at
    issue.cluster.status_changed_by = user
    issue.cluster.escalation_state = {
        "pending_input_revision": 2,
        "evaluated_input_revision": 2,
        "reason": {"current_count": 99},
        "progress": {"entry_checks": 2},
    }
    issue.cluster.save(
        update_fields=[
            "status",
            "status_origin",
            "status_revision",
            "status_changed_at",
            "status_changed_by",
            "escalation_state",
            "updated_at",
        ]
    )

    first_result, second = _attach_sampled_occurrence(
        observe_project,
        monkeypatch,
        scope=scope,
        issue=issue,
        prototype=first,
        mechanism=mechanism,
        identity="reopen-first-recurrence",
        idempotency_key="reopen-first-recurrence",
    )

    assert issue.cluster.status == FeedIssueStatus.REOPENED
    assert issue.cluster.status_origin == "system"
    assert issue.cluster.status_revision == 2
    assert issue.cluster.status_changed_by is None
    assert issue.cluster.status_changed_at is not None
    assert issue.cluster.status_changed_at > resolved_at
    assert "reason" not in issue.cluster.escalation_state
    assert "progress" not in issue.cluster.escalation_state
    assert issue.cluster.escalation_state["evaluated_input_revision"] == 2
    assert issue.protected is True
    assert len(first_result["reopened_issues"]) == 1
    assert first_result["reopened_issues"][0]["from_status"] == "resolved"
    assert first_result["reopened_issues"][0]["to_status"] == "reopened"
    assert first_result["reopened_issues"][0]["occurrence_ids"] == [str(second.pk)]

    reopened_at = issue.cluster.status_changed_at

    # Second recurrence keeps REOPENED sticky: never bounces to FOR_REVIEW and
    # does not overwrite status_changed_at or re-emit reopened_issues.
    second_result, _third = _attach_sampled_occurrence(
        observe_project,
        monkeypatch,
        scope=scope,
        issue=issue,
        prototype=first,
        mechanism=mechanism,
        identity="reopen-second-recurrence",
        idempotency_key="reopen-second-recurrence",
    )

    assert issue.cluster.status == FeedIssueStatus.REOPENED
    assert issue.cluster.status_origin == "system"
    assert issue.cluster.status_revision == 2
    assert issue.cluster.status_changed_at == reopened_at
    assert issue.cluster.status_changed_by is None
    assert issue.cluster.error_count == 3
    assert second_result["reopened_issues"] == []


def test_escalation_policy_keeps_reopened_sticky_and_allows_escalation():
    low_volume = evaluate(
        status="reopened",
        origin="system",
        state={},
        counts=Counts(current=2, historical=24, affected_traces=2),
        policy=Policy(),
        boundary=T,
        input_revision=1,
    )
    assert low_volume.status == "reopened"
    assert not low_volume.transitioned

    state = {}
    for minute in (0, 5, 10):
        step = evaluate(
            status="reopened",
            origin="system",
            state=state,
            counts=Counts(current=25, historical=120, affected_traces=10),
            policy=Policy(),
            boundary=T + timedelta(minutes=minute),
            input_revision=1,
        )
        assert step.status == "reopened"
        state = step.state

    escalated = evaluate(
        status="reopened",
        origin="system",
        state=state,
        counts=Counts(current=25, historical=120, affected_traces=10),
        policy=Policy(),
        boundary=T + timedelta(minutes=15),
        input_revision=1,
    )
    assert escalated.status == "escalating"
    assert escalated.transitioned is True


@override_settings(
    ERROR_FEED_ESCALATION_MODE="enabled",
    ERROR_FEED_ESCALATION_WORKSPACE_IDS=("*",),
    ERROR_FEED_ESCALATION_SOURCES=("scanner", "eval"),
)
def test_evaluate_issue_db_keeps_reopened_sticky_and_escalates_on_spike(
    observe_project,
):
    cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="S-EVALREOP",
        error_type="refund_mismatch",
        issue_group="Tool Failures",
        title="Refund misses promo credit",
        source=ClusterSource.SCANNER,
        status=FeedIssueStatus.REOPENED,
        status_origin="system",
        status_changed_at=T - timedelta(hours=1),
        escalation_state={
            "membership_reset_revision": 1,
            "evaluated_membership_reset_revision": 0,
        },
        error_count=4,
        total_events=4,
        unique_traces=3,
        first_seen=T - timedelta(days=2),
        last_seen=T,
    )

    with patch.object(
        feed_escalation,
        "count_occurrences",
        return_value=Counts(current=2, historical=24, affected_traces=2),
    ):
        assert feed_escalation.evaluate_issue(cluster.pk, now=T) == "evaluated"

    cluster.refresh_from_db()
    assert cluster.status == FeedIssueStatus.REOPENED
    assert cluster.escalation_state["evaluated_membership_reset_revision"] == 1

    with patch.object(
        feed_escalation,
        "count_occurrences",
        return_value=Counts(current=25, historical=120, affected_traces=10),
    ):
        for minute in (5, 10, 15, 20):
            assert (
                feed_escalation.evaluate_issue(
                    cluster.pk, now=T + timedelta(minutes=minute)
                )
                == "evaluated"
            )

    cluster.refresh_from_db()
    assert cluster.status == FeedIssueStatus.ESCALATING


def test_human_triage_out_of_reopened_and_api_filter_stats_contract(
    auth_client, observe_project, user, entitled
):
    now = timezone.now()
    reopened_cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="S-REOPEN01",
        error_type="refund_mismatch",
        issue_group="Tool Failures",
        title="Refund amount ignores promo credit",
        source=ClusterSource.SCANNER,
        status=FeedIssueStatus.REOPENED,
        status_origin="system",
        status_changed_at=now,
        status_changed_by=None,
        error_count=4,
        total_events=4,
        unique_traces=3,
        first_seen=now - timedelta(days=2),
        last_seen=now,
    )
    TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="S-RESOLV01",
        error_type="timeout",
        issue_group="Tool Failures",
        title="Upstream timeout on checkout",
        source=ClusterSource.SCANNER,
        status=FeedIssueStatus.RESOLVED,
        status_origin="manual",
        status_changed_at=now - timedelta(hours=3),
        status_changed_by=user,
        error_count=2,
        total_events=2,
        unique_traces=2,
        first_seen=now - timedelta(days=1),
        last_seen=now - timedelta(hours=4),
    )

    with (
        patch.object(feed_queries, "_page_members", return_value=({}, {})),
        patch.object(feed_queries, "_fetch_trends_batch", return_value={}),
        patch.object(
            feed_queries, "_fetch_users_affected_batch", return_value={}
        ) as users_batch,
        patch.object(feed_queries, "_fetch_sessions_batch", return_value={}),
        patch.object(feed_queries, "_fetch_latest_trace_id_batch", return_value={}),
        patch.object(feed_queries, "_voice_projects", return_value=(set(), {})),
    ):
        with patch.object(
            feed_queries,
            "_cluster_member_keys",
            wraps=feed_queries._cluster_member_keys,
        ) as member_keys:
            stats_res = auth_client.get(
                STATS_URL, {"project_id": str(observe_project.id)}
            )
        assert stats_res.status_code == 200, stats_res.data
        assert stats_res.data["result"] == {
            "total_errors": 2,
            "escalating": 0,
            "for_review": 0,
            "reopened": 1,
            "acknowledged": 0,
            "resolved": 1,
        }
        member_keys.assert_not_called()
        users_batch.assert_not_called()

        filtered = auth_client.get(
            LIST_URL,
            {"project_id": str(observe_project.id), "status": FeedIssueStatus.REOPENED},
        )
        assert filtered.status_code == 200, filtered.data
        assert filtered.data["result"]["total"] == 1
        row = filtered.data["result"]["data"][0]
        assert row["cluster_id"] == reopened_cluster.cluster_id
        assert row["status"] == FeedIssueStatus.REOPENED
        assert row["status_changed_at"] is not None

        # Human triage: REOPENED -> ACKNOWLEDGED -> RESOLVED
        ack_res = auth_client.patch(
            f"{LIST_URL}{reopened_cluster.cluster_id}/",
            {"status": FeedIssueStatus.ACKNOWLEDGED},
            format="json",
        )
        assert ack_res.status_code == 200, ack_res.data
        assert ack_res.data["result"]["row"]["status"] == FeedIssueStatus.ACKNOWLEDGED
        assert ack_res.data["result"]["row"]["status_origin"] == "manual"

        reopened_cluster.refresh_from_db()
        assert reopened_cluster.status == FeedIssueStatus.ACKNOWLEDGED
        assert reopened_cluster.status_changed_by_id == user.id

        res_res = auth_client.patch(
            f"{LIST_URL}{reopened_cluster.cluster_id}/",
            {"status": FeedIssueStatus.RESOLVED},
            format="json",
        )
        assert res_res.status_code == 200, res_res.data
        assert res_res.data["result"]["row"]["status"] == FeedIssueStatus.RESOLVED


def test_serializers_alert_filters_and_clustering_guards_handle_reopened(
    auth_client, observe_project, entitled
):
    list_query = FeedListQuerySerializer(data={"status": FeedIssueStatus.REOPENED})
    assert list_query.is_valid(), list_query.errors

    patch_body = FeedUpdateBodySerializer(data={"status": FeedIssueStatus.REOPENED})
    assert patch_body.is_valid(), patch_body.errors

    assert "reopened" in FeedStatsSerializer().fields
    assert "status_changed_at" in FeedListRowSerializer().fields

    validated = _validate_filters({"statuses": [FeedIssueStatus.REOPENED]})
    assert validated == {"statuses": ["reopened"]}

    options_res = auth_client.get("/tracer/alerts/options/?kind=error_feed")
    assert options_res.status_code == 200, options_res.data
    assert FeedIssueStatus.REOPENED in options_res.data["result"]["statuses"]

    rule = ErrorFeedAlertRule(
        trigger_type=FeedAlertTrigger.OCCURRENCES_CROSSED,
        trigger_value=2,
        filters={"statuses": [FeedIssueStatus.REOPENED]},
    )
    event = ErrorFeedIssueEvent(
        event_kind="issue_changed",
        before={"status": FeedIssueStatus.RESOLVED, "occurrences": 1, "visible": True},
        after={"status": FeedIssueStatus.REOPENED, "occurrences": 2, "visible": True},
    )
    assert _matches(rule, event) is True

    assert FeedIssueStatus.REOPENED in scan_clustering._TRIAGED
    cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="S-GUARD01",
        error_type="guard",
        issue_group="Guardrails",
        title="Guarded reopened issue",
        status=FeedIssueStatus.REOPENED,
    )
    assert eval_clustering._owned_by_a_person(cluster) is True
