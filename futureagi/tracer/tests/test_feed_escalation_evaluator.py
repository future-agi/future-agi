"""Persistence, silence recovery, retries and explicit manual status intent."""

from datetime import timedelta

import pytest

from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.services.feed_escalation import (
    evaluate_issue,
    request_evaluation,
    sweep_issues,
)
from tracer.services.feed_escalation_settings import update_policy
from tracer.tests.test_feed_alerts import slack_connection as _slack_connection
from tracer.tests.test_feed_escalation_inputs import add_scan_finding
from tracer.tests.test_feed_escalation_inputs import legacy_issue as _legacy_issue
from tracer.tests.test_feed_escalation_policy import T
from tracer.types.feed_types import FeedUpdatePayload

pytestmark = [pytest.mark.integration, pytest.mark.django_db]
legacy_issue = _legacy_issue
slack_connection = _slack_connection


@pytest.fixture(autouse=True)
def enabled_rollout(settings):
    settings.ERROR_FEED_ESCALATION_MODE = "enabled"
    settings.ERROR_FEED_ESCALATION_WORKSPACE_IDS = ("*",)
    settings.ERROR_FEED_ESCALATION_SOURCES = ("scanner", "eval")


def tick(cluster, minute=0):
    result = evaluate_issue(cluster.pk, now=T + timedelta(minutes=minute + 10))
    cluster.refresh_from_db()
    return result


def test_new_issue_starts_for_review_with_system_ownership(legacy_issue):
    cluster, _scan = legacy_issue
    assert cluster.status == "for_review"
    assert cluster.status_origin == "system"


def test_real_findings_confirm_escalation_and_recover_without_arrivals(legacy_issue):
    cluster, scan = legacy_issue
    for _ in range(20):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    request_evaluation(cluster.pk, now=T + timedelta(minutes=10))
    for minute in (0, 5, 10):
        tick(cluster, minute)
        assert cluster.status == "for_review"
    tick(cluster, 15)
    assert cluster.status == "escalating"
    assert cluster.status_revision == 1
    assert cluster.escalation_state["reason"]["current_count"] == 20
    tick(cluster, 15)
    assert cluster.status_revision == 1
    for minute in (20, 25, 30, 35, 40, 45, 50, 55):
        tick(cluster, minute)
    assert cluster.status == "for_review"
    assert cluster.status_revision == 2
    assert cluster.escalation_state["reason"]["current_count"] == 0


@pytest.mark.parametrize(
    "status", ["for_review", "escalating", "acknowledged", "resolved"]
)
def test_manual_selection_is_preserved_during_growth_and_quiet(legacy_issue, status):
    cluster, scan = legacy_issue
    cluster.status = status
    cluster.status_origin = "manual"
    cluster.save(update_fields=["status", "status_origin"])
    for _ in range(40):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    for minute in (0, 5, 10, 15, 80):
        tick(cluster, minute)
    assert cluster.status == status
    assert cluster.status_revision == 0


def test_same_value_manual_patch_records_ownership(legacy_issue, user):
    from tracer.queries.feed import _set_cluster_update_fields

    cluster, _scan = legacy_issue
    fields = _set_cluster_update_fields(
        cluster,
        FeedUpdatePayload(status="for_review", actor_id=user.id),
        changed_only=True,
    )
    cluster.save(update_fields=fields)
    cluster.refresh_from_db()
    assert cluster.status_origin == "manual"
    assert cluster.status_changed_by_id == user.id
    assert cluster.status_revision == 1


def test_settings_save_does_not_change_status_and_sweep_finds_mismatch(
    legacy_issue, workspace, user, monkeypatch
):
    cluster, scan = legacy_issue
    for _ in range(20):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    tick(cluster)
    monkeypatch.setattr("django.utils.timezone.now", lambda: T + timedelta(minutes=11))
    policy = update_policy(
        workspace=workspace,
        actor=user,
        expected_revision=0,
        changes={"min_findings": 30},
    )
    cluster.refresh_from_db()
    assert cluster.status == "for_review"
    result = sweep_issues(now=T + timedelta(minutes=15), workspace_id=workspace.id)
    cluster.refresh_from_db()
    assert result["evaluated"] == 1
    assert cluster.escalation_state["evaluated_policy_revision"] == policy.revision
    assert cluster.escalation_state["progress"]["entry_checks"] == 0


def test_settings_save_waits_for_next_settled_boundary(
    legacy_issue, workspace, user, monkeypatch
):
    cluster, scan = legacy_issue
    for _ in range(20):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    tick(cluster)
    monkeypatch.setattr("django.utils.timezone.now", lambda: T + timedelta(minutes=11))
    policy = update_policy(
        workspace=workspace, actor=user, expected_revision=0, changes={"entry_delta": 9}
    )
    assert evaluate_issue(cluster.pk, now=T + timedelta(minutes=12)) == "skipped"
    cluster.refresh_from_db()
    assert cluster.status == "for_review"
    assert cluster.escalation_state["evaluated_policy_revision"] == 0
    assert cluster.escalation_next_evaluation_at == T + timedelta(minutes=15)
    assert sweep_issues(now=T + timedelta(minutes=13))["evaluated"] == 0
    assert evaluate_issue(cluster.pk, now=T + timedelta(minutes=15)) == "evaluated"
    cluster.refresh_from_db()
    assert cluster.escalation_state["evaluated_policy_revision"] == policy.revision
    assert cluster.escalation_state["progress"]["entry_checks"] == 1


def test_failed_query_preserves_status_and_resets_candidate(legacy_issue, monkeypatch):
    from tracer.services.feed_escalation_inputs import CountUnavailable

    cluster, scan = legacy_issue
    for _ in range(20):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    tick(cluster)

    def unavailable(*args, **kwargs):
        raise CountUnavailable("missing occurrence timestamp")

    monkeypatch.setattr(
        "tracer.services.feed_escalation.count_occurrences", unavailable
    )
    result = tick(cluster, 5)
    assert result == "error"
    assert cluster.status == "for_review"
    assert cluster.escalation_state["progress"]["entry_checks"] == 0
    assert cluster.escalation_state["reason"]["current_count"] == 20


@pytest.mark.parametrize(
    "driver_error",
    [
        "QueryCanceled",  # statement_timeout
        "LockNotAvailable",  # lock_timeout
    ],
)
def test_count_past_its_limit_is_recorded_as_a_timeout(
    legacy_issue, monkeypatch, driver_error
):
    import psycopg
    from django.db import OperationalError

    cluster, scan = legacy_issue
    for _ in range(20):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    tick(cluster)

    def timed_out(*args, **kwargs):
        error = OperationalError("limit reached")
        error.__cause__ = getattr(psycopg.errors, driver_error)("limit reached")
        raise error

    monkeypatch.setattr("tracer.services.feed_escalation.count_occurrences", timed_out)
    assert tick(cluster, 5) == "error"
    assert cluster.status == "for_review"
    # Told apart from a failed count, and retried at the next cadence.
    assert cluster.escalation_state["evaluation_error"] == "CountTimedOut"
    assert cluster.escalation_next_evaluation_at == T + timedelta(minutes=20)
    assert cluster.escalation_state["reason"]["current_count"] == 20


def test_other_database_errors_keep_their_own_name(legacy_issue, monkeypatch):
    from django.db import OperationalError

    cluster, scan = legacy_issue
    for _ in range(20):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    tick(cluster)

    def refused(*args, **kwargs):
        raise OperationalError("connection refused")

    monkeypatch.setattr("tracer.services.feed_escalation.count_occurrences", refused)
    assert tick(cluster, 5) == "error"
    assert cluster.escalation_state["evaluation_error"] == "OperationalError"


def test_structural_change_requires_fresh_confirmation(legacy_issue):
    cluster, scan = legacy_issue
    for _ in range(20):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    for minute in (0, 5, 10, 15):
        tick(cluster, minute)
    assert cluster.status == "escalating"
    request_evaluation(cluster.pk, structural=True, now=T + timedelta(minutes=30))
    tick(cluster, 20)
    assert cluster.status == "for_review"
    assert (
        cluster.escalation_state["reason"]["transition_reason"] == "membership_changed"
    )


def test_simulation_is_not_evaluated(legacy_issue):
    from simulate.models.run_test import RunTest
    from simulate.models.test_execution import TestExecution

    cluster, _scan = legacy_issue
    run = RunTest.objects.create(
        name="Simulation",
        organization=cluster.project.organization,
        workspace=cluster.project.workspace,
    )
    cluster.test_execution = TestExecution.objects.create(run_test=run)
    cluster.target_type = "simulation"
    cluster.save(update_fields=["target_type", "test_execution"])
    assert tick(cluster) == "skipped"
    assert cluster.escalation_state == {}


def test_shadow_mode_records_decision_without_changing_status(legacy_issue, settings):
    settings.ERROR_FEED_ESCALATION_MODE = "shadow"
    cluster, scan = legacy_issue
    for _ in range(20):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    for minute in (0, 5, 10, 15):
        tick(cluster, minute)
    assert cluster.status == "for_review"
    assert cluster.status_revision == 0
    assert cluster.escalation_state["shadow_status"] == "escalating"


def test_disable_and_workspace_gate_leave_issues_untouched(legacy_issue, settings):
    cluster, _scan = legacy_issue
    settings.ERROR_FEED_ESCALATION_MODE = "disabled"
    assert tick(cluster) == "skipped"
    assert cluster.escalation_state == {}
    settings.ERROR_FEED_ESCALATION_MODE = "enabled"
    settings.ERROR_FEED_ESCALATION_WORKSPACE_IDS = (
        "99999999-9999-4999-8999-999999999999",
    )
    assert tick(cluster) == "skipped"
    assert cluster.escalation_state == {}


def test_enabling_after_shadow_requires_fresh_confirmation(legacy_issue, settings):
    settings.ERROR_FEED_ESCALATION_MODE = "shadow"
    cluster, scan = legacy_issue
    for _ in range(20):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    for minute in (0, 5, 10, 15):
        tick(cluster, minute)
    settings.ERROR_FEED_ESCALATION_MODE = "enabled"
    tick(cluster, 20)
    assert cluster.status == "for_review"
    assert cluster.escalation_state["progress"]["entry_checks"] == 1


def test_unsettled_findings_are_scheduled_without_requiring_another_attachment(
    legacy_issue,
):
    cluster, scan = legacy_issue
    for _ in range(20):
        add_scan_finding(cluster, scan, T + timedelta(minutes=1))
    request_evaluation(cluster.pk, now=T + timedelta(minutes=10))
    tick(cluster)
    assert cluster.status == "for_review"
    assert cluster.escalation_next_evaluation_at == T + timedelta(minutes=15)
    for minute in (15, 20, 25, 30):
        sweep_issues(
            now=T + timedelta(minutes=minute), workspace_id=cluster.project.workspace_id
        )
    cluster.refresh_from_db()
    assert cluster.status == "escalating"
    assert cluster.status_revision == 1


def test_scheduled_sweep_drains_more_than_one_batch(legacy_issue, monkeypatch):
    from tracer.services.feed_escalation import sweep_feed_escalations

    cluster, _scan = legacy_issue
    siblings = [
        TraceErrorGroup(
            project=cluster.project,
            source="scanner",
            target_type="error_feed",
            cluster_id=f"drain-{index}",
            status="for_review",
            status_origin="system",
        )
        for index in range(501)
    ]
    TraceErrorGroup.no_workspace_objects.bulk_create(siblings)
    visited = []

    def evaluate_and_mark(key, **kwargs):
        visited.append(key)
        TraceErrorGroup.no_workspace_objects.filter(pk=key).update(
            escalation_state={"evaluated_policy_revision": 0},
        )
        return "evaluated"

    monkeypatch.setattr(
        "tracer.services.feed_escalation.evaluate_issue", evaluate_and_mark
    )
    result = sweep_feed_escalations._original_func(
        workspace_id=str(cluster.project.workspace_id)
    )
    assert result["evaluated"] == 502
    assert len(set(visited)) == 502


def _due_siblings(cluster, count):
    TraceErrorGroup.no_workspace_objects.bulk_create(
        TraceErrorGroup(
            project=cluster.project,
            source="scanner",
            target_type="error_feed",
            cluster_id=f"due-{index}",
            status="for_review",
            status_origin="system",
        )
        for index in range(count)
    )


@pytest.fixture
def sweep(monkeypatch):
    """The sweep body, with re-enqueueing turned into a failure."""
    from tracer.services.feed_escalation import sweep_feed_escalations

    def no_continuation(*args, **kwargs):
        raise AssertionError("the sweep must not re-enqueue itself")

    monkeypatch.setattr(sweep_feed_escalations, "delay", no_continuation)
    monkeypatch.setattr(sweep_feed_escalations, "apply_async", no_continuation)
    return lambda cluster: sweep_feed_escalations._original_func(
        workspace_id=str(cluster.project.workspace_id)
    )


def test_sweep_stops_at_its_budget_without_a_continuation(
    legacy_issue, monkeypatch, sweep
):
    cluster, _scan = legacy_issue
    _due_siblings(cluster, 3)
    clock = [0.0]

    def evaluate_and_spend_budget(key, **kwargs):
        clock[0] = 1000.0
        return "evaluated"

    monkeypatch.setattr("tracer.services.feed_escalation.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "tracer.services.feed_escalation.evaluate_issue", evaluate_and_spend_budget
    )
    assert sweep(cluster)["evaluated"] == 1


def test_sweep_that_waited_past_its_budget_evaluates_nothing(
    legacy_issue, monkeypatch, sweep
):
    cluster, _scan = legacy_issue
    visited = []
    monkeypatch.setattr(
        "tracer.services.feed_escalation._activity_seconds_left", lambda default: 40
    )
    monkeypatch.setattr(
        "tracer.services.feed_escalation.evaluate_issue",
        lambda key, **kwargs: visited.append(key) or "evaluated",
    )
    assert sweep(cluster) == {"evaluated": 0, "error": 0, "stale": 0, "skipped": 0}
    assert visited == []


def test_cancelled_sweep_returns_after_the_issue_in_hand(
    legacy_issue, monkeypatch, sweep
):
    cluster, _scan = legacy_issue
    _due_siblings(cluster, 3)
    visited = []
    monkeypatch.setattr(
        "tracer.services.feed_escalation._activity_cancelled", lambda: bool(visited)
    )
    monkeypatch.setattr(
        "tracer.services.feed_escalation.evaluate_issue",
        lambda key, **kwargs: visited.append(key) or "evaluated",
    )
    assert sweep(cluster)["evaluated"] == 1
    assert len(visited) == 1


def test_database_error_on_one_issue_does_not_end_the_sweep(
    legacy_issue, monkeypatch, sweep
):
    from django.db import DatabaseError

    cluster, _scan = legacy_issue
    _due_siblings(cluster, 3)
    visited = []

    def fail_first(key, **kwargs):
        visited.append(key)
        if len(visited) == 1:
            raise DatabaseError("canceling statement due to lock timeout")
        return "evaluated"

    monkeypatch.setattr("tracer.services.feed_escalation.evaluate_issue", fail_first)
    result = sweep(cluster)
    assert result["error"] == 1
    assert result["evaluated"] == 3
    assert len(set(visited)) == 4


def _legacy(cluster, status):
    # As written before 0117 or by an old pod during the rollout.
    TraceErrorGroup.no_workspace_objects.filter(pk=cluster.pk).update(
        status=status, status_origin="legacy_unknown"
    )
    cluster.refresh_from_db()


def test_legacy_escalating_issue_keeps_status_until_quiet_then_recovers(legacy_issue):
    cluster, scan = legacy_issue
    _legacy(cluster, "escalating")
    for _ in range(20):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    tick(cluster)
    assert cluster.status == "escalating"
    assert cluster.status_origin == "system"
    assert cluster.status_revision == 0
    for minute in range(5, 60, 5):
        tick(cluster, minute)
    assert cluster.status == "for_review"
    assert cluster.status_revision == 1


def test_legacy_for_review_issue_joins_automation(legacy_issue):
    cluster, scan = legacy_issue
    _legacy(cluster, "for_review")
    for _ in range(20):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    for minute in (0, 5, 10, 15):
        tick(cluster, minute)
    assert cluster.status == "escalating"
    assert cluster.status_origin == "system"


@pytest.mark.parametrize("status", ["acknowledged", "resolved"])
def test_closed_legacy_issue_stays_out_of_automation(legacy_issue, status):
    cluster, scan = legacy_issue
    _legacy(cluster, status)
    for _ in range(40):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    for minute in (0, 5, 10, 15, 80):
        assert tick(cluster, minute) == "skipped"
    assert (cluster.status, cluster.status_origin) == (status, "legacy_unknown")
    assert cluster.status_revision == 0


def test_shadow_mode_leaves_legacy_issue_unchanged_until_enabled(
    legacy_issue, settings
):
    settings.ERROR_FEED_ESCALATION_MODE = "shadow"
    cluster, _scan = legacy_issue
    _legacy(cluster, "escalating")
    for minute in (0, 5, 10):
        tick(cluster, minute)
    assert (cluster.status, cluster.status_origin) == ("escalating", "legacy_unknown")
    assert cluster.status_revision == 0
    assert cluster.escalation_state["shadow_status"] == "for_review"
    settings.ERROR_FEED_ESCALATION_MODE = "enabled"
    for minute in (15, 20, 25):
        tick(cluster, minute)
    assert (cluster.status, cluster.status_origin) == ("for_review", "system")


def test_merge_skips_a_pair_deleted_concurrently(legacy_issue):
    from tracer.queries.scan_clustering import _merge_pg

    cluster, _scan = legacy_issue
    with pytest.raises(TraceErrorGroup.DoesNotExist):
        _merge_pg(cluster.cluster_id, "S-DELETED", str(cluster.project_id))


def test_legacy_merge_requests_fresh_confirmation_and_keeps_occurrence_times(
    legacy_issue,
):
    from tracer.queries.scan_clustering import _merge_pg

    cluster, scan = legacy_issue
    cluster.status = "escalating"
    cluster.save(update_fields=["status"])
    absorbed = TraceErrorGroup.no_workspace_objects.create(
        project=cluster.project,
        cluster_id="S-MERGED",
        error_type="tool",
    )
    for _ in range(20):
        add_scan_finding(absorbed, scan, T - timedelta(minutes=20))
    assert _merge_pg(
        cluster.cluster_id, absorbed.cluster_id, str(cluster.project_id)
    ) == (
        cluster.cluster_id,
        absorbed.cluster_id,
    )
    cluster.refresh_from_db()
    assert cluster.escalation_state["membership_reset_revision"] == 1
    tick(cluster)
    assert cluster.status == "for_review"
    assert cluster.escalation_state["reason"]["current_count"] == 20
    assert (
        cluster.escalation_state["reason"]["transition_reason"] == "membership_changed"
    )


def test_legacy_merge_does_not_discard_manual_for_review_selection(legacy_issue):
    from tracer.queries.scan_clustering import _merge_pg

    cluster, _scan = legacy_issue
    manually_reviewed = TraceErrorGroup.no_workspace_objects.create(
        project=cluster.project,
        cluster_id="S-MANUAL-REVIEW",
        error_type="tool",
        status="for_review",
        status_origin="manual",
    )
    kept, _absorbed = _merge_pg(
        cluster.cluster_id, manually_reviewed.cluster_id, str(cluster.project_id)
    )
    assert kept == manually_reviewed.cluster_id
    manually_reviewed.refresh_from_db()
    assert manually_reviewed.status_origin == "manual"
    assert manually_reviewed.status == "for_review"
    assert manually_reviewed.escalation_state == {}


def test_live_transition_records_alert_event_once(
    legacy_issue, organization, workspace, user, slack_connection, observe_project
):
    from tracer.models.feed_alert import ErrorFeedIssueEvent, FeedAlertTrigger
    from tracer.services.feed_alerts.events import _matches
    from tracer.tests.test_feed_alerts import _rule

    cluster, scan = legacy_issue
    rule = _rule(
        organization,
        workspace,
        user,
        slack_connection,
        observe_project,
        trigger_type=FeedAlertTrigger.ESCALATING,
    )
    for _ in range(20):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    for minute in (0, 5, 10, 15, 15):
        tick(cluster, minute)
    events = ErrorFeedIssueEvent.no_workspace_objects.filter(cluster=cluster)
    assert events.count() == 1
    event = events.get()
    assert event.before["status"] == "for_review"
    assert event.after["status"] == "escalating"
    assert event.source_key == f"escalation:{cluster.pk}:1"
    assert _matches(rule, event)


def test_evaluation_reads_and_writes_run_under_transaction_limits(
    legacy_issue, monkeypatch, settings
):
    from contextlib import contextmanager

    from tracer.services import feed_escalation

    settings.ERROR_FEED_ESCALATION_STATEMENT_TIMEOUT_MS = 4_000
    settings.ERROR_FEED_ESCALATION_READ_TIMEOUT_MS = 9_000
    settings.ERROR_FEED_ESCALATION_LOCK_TIMEOUT_MS = 750
    applied = []
    real = feed_escalation.local_limits

    @contextmanager
    def recording(*, statement_ms, lock_ms, using="default"):
        applied.append((statement_ms, lock_ms))
        with real(statement_ms=statement_ms, lock_ms=lock_ms, using=using):
            yield

    monkeypatch.setattr(feed_escalation, "local_limits", recording)
    cluster, scan = legacy_issue
    add_scan_finding(cluster, scan, T - timedelta(minutes=20))

    assert tick(cluster) in {"evaluated", "error"}
    # The occurrence count read, then the locked write.
    assert applied == [(9_000, 750), (4_000, 750)]


def _skewed_finding(cluster, scan, recorded_at):
    from tracer.models.trace_scan import TraceScanIssue

    finding = add_scan_finding(cluster, scan, T + timedelta(days=1))
    TraceScanIssue.no_workspace_objects.filter(pk=finding.pk).update(
        created_at=recorded_at
    )


def test_future_occurrence_does_not_block_escalation(legacy_issue):
    cluster, scan = legacy_issue
    for _ in range(19):
        add_scan_finding(cluster, scan, T - timedelta(minutes=20))
    _skewed_finding(cluster, scan, T - timedelta(minutes=15))
    request_evaluation(cluster.pk, now=T + timedelta(minutes=10))
    for minute in (0, 5, 10, 15):
        tick(cluster, minute)
        assert cluster.escalation_state.get("evaluation_error") is None
    assert cluster.status == "escalating"
    assert cluster.escalation_state["reason"]["current_count"] == 20


def test_future_occurrence_received_after_the_boundary_is_scheduled(legacy_issue):
    cluster, scan = legacy_issue
    _skewed_finding(cluster, scan, T + timedelta(minutes=5))
    tick(cluster)
    assert cluster.escalation_state.get("evaluation_error") is None
    assert cluster.escalation_next_evaluation_at == T + timedelta(minutes=20)
    tick(cluster, 10)
    assert cluster.escalation_state["reason"]["current_count"] == 1
