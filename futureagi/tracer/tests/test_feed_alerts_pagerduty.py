"""PagerDuty as an Error Feed alert channel: page on open, resolve on resolve."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.db import connection as db_connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services.credentials import CredentialManager
from tracer.models.feed_alert import (
    ErrorFeedAlertDelivery,
    ErrorFeedAlertIssueState,
    ErrorFeedAlertRule,
    ErrorFeedIssueEvent,
    FeedAlertChannel,
    FeedAlertDeliveryStatus,
    FeedAlertTrigger,
)
from tracer.models.trace_error_analysis import (
    ClusterSource,
    FeedIssueStatus,
    Priority,
    TraceErrorGroup,
)
from tracer.services.feed_alerts import events, rules

ROUTING_KEY = "R0UTINGKEYFEED000000000000000000"


@pytest.fixture(autouse=True)
def _credentials(monkeypatch):
    monkeypatch.setattr(
        CredentialManager,
        "decrypt",
        lambda value: {"bot_token": "xoxb-test", "routing_key": ROUTING_KEY},
    )


def _connection(
    organization,
    workspace,
    user,
    platform,
    external_name,
    credentials=b"test-credentials",
):
    return IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        platform=platform,
        display_name=external_name,
        host_url="https://example.com",
        encrypted_credentials=credentials,
        external_project_name=external_name,
        status=ConnectionStatus.ACTIVE,
        backfill_completed=True,
    )


@pytest.fixture
def pagerduty_connection(organization, workspace, user):
    return _connection(
        organization, workspace, user, IntegrationPlatform.PAGERDUTY, "P-ONCALL"
    )


@pytest.fixture
def slack_connection(organization, workspace, user):
    return _connection(
        organization, workspace, user, IntegrationPlatform.SLACK, "T-ALERTS"
    )


@pytest.fixture
def issue(observe_project):
    return TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="PAGE-1",
        error_type="tool_failure",
        source=ClusterSource.SCANNER,
        issue_group="Tool failures",
        issue_category="Timeout",
        title="The payment tool timed out",
        error_count=3,
        total_events=3,
        unique_traces=2,
        priority=Priority.HIGH,
        status=FeedIssueStatus.ESCALATING,
        severity_assessment_status="assessed",
        severity_source="model",
    )


@pytest.fixture
def pagerduty_rule(
    organization, workspace, user, observe_project, pagerduty_connection
):
    return ErrorFeedAlertRule.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        project=observe_project,
        name="Page on-call",
        trigger_type=FeedAlertTrigger.NEW_ISSUE,
        channel=FeedAlertChannel.PAGERDUTY,
        pagerduty_connection=pagerduty_connection,
        cooldown_seconds=300,
    )


def _event(issue, key, *, kind, before, after):
    project = issue.project
    return ErrorFeedIssueEvent.no_workspace_objects.create(
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        project=project,
        cluster=issue,
        event_kind=kind,
        source_key=key,
        before=before,
        after=after,
    )


def _opened(issue, key="open"):
    snapshot = {**events.issue_snapshot(issue), "severity": "high"}
    return _event(issue, key, kind="new_issue", before={}, after=snapshot)


def _resolved(issue, key="resolve"):
    snapshot = {**events.issue_snapshot(issue), "severity": "high"}
    return _event(
        issue,
        key,
        kind="issue_changed",
        before=snapshot,
        after={**snapshot, "status": FeedIssueStatus.RESOLVED.value},
    )


def _escalated(issue, key):
    snapshot = {**events.issue_snapshot(issue), "severity": "high"}
    return _event(
        issue,
        key,
        kind="issue_changed",
        before={**snapshot, "status": FeedIssueStatus.FOR_REVIEW.value},
        after={**snapshot, "status": FeedIssueStatus.ESCALATING.value},
    )


def _pagerduty_post(**kwargs):
    response = MagicMock(status_code=202)
    response.raise_for_status = MagicMock()
    kwargs.setdefault("return_value", response)
    return patch("integrations.services.pagerduty_service.requests.post", **kwargs)


def _deliveries(event):
    deliveries = ErrorFeedAlertDelivery.no_workspace_objects.filter(event=event)
    return list(deliveries.order_by("channel_id"))


@pytest.mark.django_db
class TestPagerDutyFeedDelivery:
    def test_pages_on_open_and_resolves_on_resolve_while_slack_is_unchanged(
        self,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
        pagerduty_rule,
        issue,
    ):
        slack_rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Slack alert",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_connection=slack_connection,
            slack_channel_id="C0123456789",
            slack_channel_name="production-alerts",
            cooldown_seconds=300,
        )
        dedup_key = f"futureagi-feed-alert:{pagerduty_rule.id}:{issue.pk}"

        opened = _opened(issue)
        events._queue_event(opened)
        assert [(d.rule_id, d.channel_id) for d in _deliveries(opened)] == [
            (slack_rule.id, "C0123456789"),
            (pagerduty_rule.id, "pagerduty"),
        ]
        with (
            _pagerduty_post() as post,
            patch(
                "integrations.services.slack_service.SlackService.post_message",
                return_value={"ts": "1.1"},
            ) as slack_post,
        ):
            for delivery in _deliveries(opened):
                events._send_delivery(delivery.id)

        trigger = post.call_args.kwargs["json"]
        assert trigger["event_action"] == "trigger"
        assert trigger["dedup_key"] == dedup_key
        assert trigger["payload"]["severity"] == "error"
        assert trigger["payload"]["source"] == "futureagi-error-feed"
        assert trigger["payload"]["custom_details"]["issue_id"] == "PAGE-1"
        assert slack_post.call_args.args[1] == "C0123456789"
        assert {d.status for d in _deliveries(opened)} == {FeedAlertDeliveryStatus.SENT}

        resolved = _resolved(issue)
        events._queue_event(resolved)
        assert [(d.rule_id, d.channel_id) for d in _deliveries(resolved)] == [
            (
                pagerduty_rule.id,
                f"pagerduty:resolve:{pagerduty_rule.pagerduty_connection_id}",
            )
        ]
        with _pagerduty_post() as post:
            events._send_delivery(_deliveries(resolved)[0].id)

        post.assert_called_once()
        assert post.call_args.kwargs["json"] == {
            "routing_key": ROUTING_KEY,
            "event_action": "resolve",
            "dedup_key": dedup_key,
        }
        assert _deliveries(resolved)[0].status == FeedAlertDeliveryStatus.SENT

    def test_resolve_retires_an_unsent_trigger_and_skips_unpaged_issues(
        self, pagerduty_rule, issue
    ):
        early = _resolved(issue, "resolve-before-page")
        events._queue_event(early)
        assert _deliveries(early) == []

        opened = _opened(issue)
        events._queue_event(opened)
        resolved = _resolved(issue)
        events._queue_event(resolved)

        (trigger,) = _deliveries(opened)
        assert trigger.status == FeedAlertDeliveryStatus.FAILED
        assert trigger.error_code == "superseded_by_resolve"
        (resolve,) = _deliveries(resolved)
        assert resolve.status == FeedAlertDeliveryStatus.PENDING

    def test_reescalation_after_a_resolve_pages_again_and_retires_the_failed_resolve(
        self, pagerduty_rule, issue
    ):
        pagerduty_rule.trigger_type = FeedAlertTrigger.ESCALATING
        pagerduty_rule.save(update_fields=["trigger_type"])
        first = _escalated(issue, "escalate-1")
        events._queue_event(first)
        with _pagerduty_post():
            events._send_delivery(_deliveries(first)[0].id)

        resolved = _resolved(issue)
        events._queue_event(resolved)
        (resolve,) = _deliveries(resolved)
        response = requests.Response()
        response.status_code = 503
        error = requests.HTTPError("503", response=response)
        with _pagerduty_post(side_effect=error):
            events._send_delivery(resolve.id)
        resolve.refresh_from_db()
        assert resolve.status == FeedAlertDeliveryStatus.RETRY

        # Still inside the cooldown of the first page.
        again = _escalated(issue, "escalate-2")
        events._queue_event(again)

        (trigger,) = _deliveries(again)
        assert trigger.status == FeedAlertDeliveryStatus.PENDING
        resolve.refresh_from_db()
        assert resolve.status == FeedAlertDeliveryStatus.FAILED
        assert resolve.error_code == "superseded_by_trigger"

    def test_deleting_a_paged_issue_resolves_its_incident(self, pagerduty_rule, issue):
        events._queue_event(_opened(issue))
        snapshot = {**events.issue_snapshot(issue), "severity": "high"}
        deleted = _event(
            issue,
            "delete",
            kind="issue_changed",
            before=snapshot,
            after={**snapshot, "visible": False},
        )
        events._queue_event(deleted)

        (resolve,) = _deliveries(deleted)
        with _pagerduty_post() as post:
            events._send_delivery(resolve.id)

        assert post.call_args.kwargs["json"] == {
            "routing_key": ROUTING_KEY,
            "event_action": "resolve",
            "dedup_key": f"futureagi-feed-alert:{pagerduty_rule.id}:{issue.pk}",
        }

    @pytest.mark.parametrize(
        ("status_code", "expected"),
        [
            (400, FeedAlertDeliveryStatus.FAILED),
            (503, FeedAlertDeliveryStatus.RETRY),
        ],
    )
    def test_failure_is_logged_without_the_routing_key(
        self, pagerduty_rule, issue, status_code, expected
    ):
        opened = _opened(issue)
        events._queue_event(opened)
        (delivery,) = _deliveries(opened)
        response = requests.Response()
        response.status_code = status_code
        error = requests.HTTPError(
            f"{status_code} for {ROUTING_KEY}", response=response
        )

        with (
            _pagerduty_post(side_effect=error),
            patch("tracer.services.feed_alerts.events.logger") as logger,
        ):
            events._send_delivery(delivery.id)

        delivery.refresh_from_db()
        assert delivery.status == expected
        assert delivery.error_code == f"http_{status_code}"
        logger.warning.assert_called_once()
        assert ROUTING_KEY not in str(logger.mock_calls)
        pagerduty_rule.refresh_from_db()
        assert pagerduty_rule.last_triggered_at is None


@pytest.mark.django_db
class TestPagerDutyFeedRules:
    @pytest.fixture(autouse=True)
    def _entitled(self, monkeypatch):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)

    def test_create_pagerduty_rule_needs_no_slack_channel(
        self, organization, workspace, user, observe_project, pagerduty_connection
    ):
        result = rules.create_rule(
            data={
                "name": "Page on-call",
                "project_id": str(observe_project.id),
                "trigger_type": FeedAlertTrigger.NEW_ISSUE,
                "channel": FeedAlertChannel.PAGERDUTY,
                "pagerduty_connection_id": str(pagerduty_connection.id),
            },
            organization=organization,
            workspace=workspace,
            user=user,
        )

        stored = ErrorFeedAlertRule.no_workspace_objects.get(pk=result["id"])
        assert stored.channel == FeedAlertChannel.PAGERDUTY
        assert stored.pagerduty_connection_id == pagerduty_connection.id
        assert stored.slack_connection_id is None
        assert stored.slack_channel_id == ""
        assert result["channel"] == "pagerduty"
        assert result["pagerduty_connection_id"] == str(pagerduty_connection.id)
        assert result["slack_connection_id"] is None

    def test_pagerduty_rule_rejects_a_connection_from_another_workspace(
        self, organization, workspace, user, observe_project
    ):
        from accounts.models.workspace import Workspace

        other_workspace = Workspace.objects.create(
            name="Other on-call",
            organization=organization,
            created_by=user,
            is_active=True,
        )
        foreign = _connection(
            organization,
            other_workspace,
            user,
            IntegrationPlatform.PAGERDUTY,
            "P-OTHER",
        )

        with pytest.raises(rules.FeedAlertError) as error:
            rules.create_rule(
                data={
                    "name": "Page on-call",
                    "trigger_type": FeedAlertTrigger.NEW_ISSUE,
                    "channel": FeedAlertChannel.PAGERDUTY,
                    "pagerduty_connection_id": str(foreign.id),
                },
                organization=organization,
                workspace=workspace,
                user=user,
            )

        assert error.value.field == "pagerduty_connection_id"
        assert not ErrorFeedAlertRule.no_workspace_objects.exists()

    def test_slack_rule_still_requires_a_slack_connection(
        self, organization, workspace, user
    ):
        with pytest.raises(rules.FeedAlertError) as error:
            rules.create_rule(
                data={
                    "name": "Slack alert",
                    "trigger_type": FeedAlertTrigger.NEW_ISSUE,
                },
                organization=organization,
                workspace=workspace,
                user=user,
            )

        assert error.value.field == "slack_connection_id"

    def test_test_notification_never_pages(
        self, organization, workspace, user, pagerduty_rule
    ):
        with (
            _pagerduty_post() as post,
            pytest.raises(rules.FeedAlertError, match="Slack rules only"),
        ):
            rules.test_rule(
                rule_id=pagerduty_rule.id,
                organization=organization,
                workspace=workspace,
                user=user,
            )
        post.assert_not_called()


KEY_A = "KEY-test-credentials"
KEY_B = "KEY-other-credentials"


@pytest.fixture
def keyed_routing(monkeypatch):
    """Each connection's routing key follows its stored credentials."""
    monkeypatch.setattr(
        CredentialManager,
        "decrypt",
        lambda value: {
            "bot_token": "xoxb-test",
            "routing_key": "KEY-" + bytes(value).decode(),
        },
    )


@pytest.fixture
def other_pagerduty_connection(organization, workspace, user):
    return _connection(
        organization,
        workspace,
        user,
        IntegrationPlatform.PAGERDUTY,
        "P-SECONDARY",
        credentials=b"other-credentials",
    )


@pytest.fixture
def other_project(organization, workspace):
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    return Project.objects.create(
        name="Second Observe Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _http_error(status_code):
    response = requests.Response()
    response.status_code = status_code
    return requests.HTTPError(str(status_code), response=response)


def _accepted(*args, **kwargs):
    response = MagicMock(status_code=202)
    response.raise_for_status = MagicMock()
    return response


def _page(rule, issue, key="open"):
    """Queue and send the rule's page for the issue; returns its event."""
    opened = _opened(issue, key)
    events._queue_event(opened)
    (trigger,) = [d for d in _deliveries(opened) if d.rule_id == rule.id]
    with _pagerduty_post():
        events._send_delivery(trigger.id)
    trigger.refresh_from_db()
    assert trigger.status == FeedAlertDeliveryStatus.SENT
    return opened


def _state(rule, issue):
    return ErrorFeedAlertIssueState.no_workspace_objects.get(rule=rule, cluster=issue)


def _resolves(rule):
    return list(
        ErrorFeedAlertDelivery.no_workspace_objects.filter(
            rule=rule, channel_id__startswith=events.PAGERDUTY_RESOLVE_CHANNEL
        ).order_by("created_at")
    )


def _sent(post):
    return [
        (call.kwargs["json"]["event_action"], call.kwargs["json"]["routing_key"])
        for call in post.call_args_list
    ]


@pytest.mark.django_db
class TestPagerDutyIncidentFollowsItsConnection:
    @pytest.fixture(autouse=True)
    def _entitled(self, monkeypatch):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)

    def _update(self, rule, data, organization, workspace, user):
        return rules.update_rule(
            rule_id=rule.id,
            data=data,
            organization=organization,
            workspace=workspace,
            user=user,
        )

    def test_connection_change_resolves_on_the_original_connection(
        self,
        organization,
        workspace,
        user,
        keyed_routing,
        pagerduty_connection,
        other_pagerduty_connection,
        pagerduty_rule,
        issue,
    ):
        opened = _page(pagerduty_rule, issue)
        assert (
            _state(pagerduty_rule, issue).pagerduty_connection_id
            == pagerduty_connection.id
        )

        self._update(
            pagerduty_rule,
            {"pagerduty_connection_id": str(other_pagerduty_connection.id)},
            organization,
            workspace,
            user,
        )

        (resolve,) = _resolves(pagerduty_rule)
        assert resolve.event_id == opened.id
        assert resolve.pagerduty_connection_id == pagerduty_connection.id
        with _pagerduty_post() as post:
            events._send_delivery(resolve.id)
        assert _sent(post) == [("resolve", KEY_A)]
        assert post.call_args.kwargs["json"][
            "dedup_key"
        ] == events.pagerduty_dedup_key(pagerduty_rule.id, issue.pk)
        resolve.refresh_from_db()
        assert resolve.status == FeedAlertDeliveryStatus.SENT
        assert _state(pagerduty_rule, issue).pagerduty_connection_id is None

        # The issue opening again pages the new connection straight away.
        reopened = _opened(issue, "open-again")
        events._queue_event(reopened)
        (trigger,) = _deliveries(reopened)
        assert trigger.pagerduty_connection_id == other_pagerduty_connection.id
        with _pagerduty_post() as post:
            events._send_delivery(trigger.id)
        assert _sent(post) == [("trigger", KEY_B)]
        assert (
            _state(pagerduty_rule, issue).pagerduty_connection_id
            == other_pagerduty_connection.id
        )

    def test_a_page_on_the_new_connection_keeps_the_old_resolve(
        self,
        organization,
        workspace,
        user,
        keyed_routing,
        other_pagerduty_connection,
        pagerduty_rule,
        issue,
    ):
        _page(pagerduty_rule, issue)
        self._update(
            pagerduty_rule,
            {"pagerduty_connection_id": str(other_pagerduty_connection.id)},
            organization,
            workspace,
            user,
        )
        reopened = _opened(issue, "open-again")
        events._queue_event(reopened)

        (resolve,) = _resolves(pagerduty_rule)
        assert resolve.status == FeedAlertDeliveryStatus.PENDING
        (trigger,) = _deliveries(reopened)
        with _pagerduty_post() as post:
            events._send_delivery(resolve.id)
            events._send_delivery(trigger.id)

        assert _sent(post) == [("resolve", KEY_A), ("trigger", KEY_B)]
        # The open incident is now the one on the new connection.
        assert (
            _state(pagerduty_rule, issue).pagerduty_connection_id
            == other_pagerduty_connection.id
        )

    def test_switching_to_slack_resolves_on_the_original_connection(
        self,
        organization,
        workspace,
        user,
        keyed_routing,
        slack_connection,
        pagerduty_rule,
        issue,
    ):
        _page(pagerduty_rule, issue)
        with patch(
            "integrations.services.slack_service.SlackService.validate_channel",
            return_value={"name": "production-alerts"},
        ):
            self._update(
                pagerduty_rule,
                {
                    "channel": FeedAlertChannel.SLACK,
                    "slack_connection_id": str(slack_connection.id),
                    "slack_channel_id": "C0123456789",
                },
                organization,
                workspace,
                user,
            )
        pagerduty_rule.refresh_from_db()
        assert pagerduty_rule.pagerduty_connection_id is None

        (resolve,) = _resolves(pagerduty_rule)
        with _pagerduty_post() as post:
            events._send_delivery(resolve.id)

        assert _sent(post) == [("resolve", KEY_A)]
        assert _state(pagerduty_rule, issue).pagerduty_connection_id is None

    @pytest.mark.parametrize("change", ["disable", "delete"])
    def test_disabling_or_deleting_the_rule_resolves_its_incident(
        self,
        organization,
        workspace,
        user,
        keyed_routing,
        pagerduty_rule,
        issue,
        change,
    ):
        _page(pagerduty_rule, issue)
        if change == "disable":
            self._update(
                pagerduty_rule, {"enabled": False}, organization, workspace, user
            )
        else:
            rules.delete_rule(
                rule_id=pagerduty_rule.id,
                organization=organization,
                workspace=workspace,
                user=user,
            )

        (resolve,) = _resolves(pagerduty_rule)
        with _pagerduty_post() as post:
            events._send_delivery(resolve.id)

        assert _sent(post) == [("resolve", KEY_A)]
        resolve.refresh_from_db()
        assert resolve.status == FeedAlertDeliveryStatus.SENT
        assert _state(pagerduty_rule, issue).pagerduty_connection_id is None

    def test_moving_the_rule_to_another_project_resolves_what_it_left(
        self,
        organization,
        workspace,
        user,
        keyed_routing,
        other_project,
        pagerduty_rule,
        issue,
    ):
        _page(pagerduty_rule, issue)

        # Still covered: renamed, then widened to every project.
        self._update(
            pagerduty_rule, {"name": "Page the team"}, organization, workspace, user
        )
        self._update(pagerduty_rule, {"project_id": None}, organization, workspace, user)
        assert _resolves(pagerduty_rule) == []

        self._update(
            pagerduty_rule,
            {"project_id": str(other_project.id)},
            organization,
            workspace,
            user,
        )

        (resolve,) = _resolves(pagerduty_rule)
        with _pagerduty_post() as post:
            events._send_delivery(resolve.id)
        assert _sent(post) == [("resolve", KEY_A)]

    def test_resolving_the_issue_reaches_an_incident_whose_rule_is_disabled(
        self, keyed_routing, pagerduty_rule, issue
    ):
        _page(pagerduty_rule, issue)
        # Disabled without the rule API, so no resolve was queued for it.
        ErrorFeedAlertRule.no_workspace_objects.filter(pk=pagerduty_rule.pk).update(
            enabled=False
        )

        before = events.issue_snapshot(issue)
        issue.status = FeedIssueStatus.RESOLVED
        issue.save(update_fields=["status"])
        events.record_issue_event(
            cluster=issue, before=before, source_key="resolve-after-disable"
        )
        resolved = ErrorFeedIssueEvent.no_workspace_objects.get(
            source_key="resolve-after-disable"
        )
        events._queue_event(resolved)

        (resolve,) = _deliveries(resolved)
        with _pagerduty_post() as post:
            events._send_delivery(resolve.id)
        assert _sent(post) == [("resolve", KEY_A)]

    def test_an_unavailable_original_connection_fails_clearly_and_stays_open(
        self,
        organization,
        workspace,
        user,
        keyed_routing,
        pagerduty_connection,
        pagerduty_rule,
        issue,
    ):
        _page(pagerduty_rule, issue)
        IntegrationConnection.no_workspace_objects.filter(
            pk=pagerduty_connection.pk
        ).update(deleted=True)
        rules.delete_rule(
            rule_id=pagerduty_rule.id,
            organization=organization,
            workspace=workspace,
            user=user,
        )

        (resolve,) = _resolves(pagerduty_rule)
        with _pagerduty_post() as post:
            events._send_delivery(resolve.id)

        post.assert_not_called()
        resolve.refresh_from_db()
        assert resolve.status == FeedAlertDeliveryStatus.FAILED
        assert resolve.error_code == "pagerduty_connection_unavailable"
        assert (
            _state(pagerduty_rule, issue).pagerduty_connection_id
            == pagerduty_connection.id
        )

    def test_merging_away_a_paged_issue_resolves_its_incident(
        self, keyed_routing, observe_project, pagerduty_rule, issue
    ):
        from tracer.queries.scan_clustering import _merge_pg

        _page(pagerduty_rule, issue)
        keep = TraceErrorGroup.objects.create(
            project=observe_project,
            cluster_id="PAGE-KEEP",
            error_type="tool_failure",
            source=ClusterSource.SCANNER,
            title="Payment tool timeouts",
            error_count=1,
            total_events=1,
            unique_traces=1,
            priority=Priority.HIGH,
            status=FeedIssueStatus.ESCALATING,
            severity_assessment_status="assessed",
            severity_source="model",
        )

        with patch("tracer.services.feed_escalation.request_evaluation"):
            merged = _merge_pg(
                keep.cluster_id, issue.cluster_id, str(observe_project.id)
            )

        assert merged == (keep.cluster_id, issue.cluster_id)
        absorbed = ErrorFeedIssueEvent.no_workspace_objects.get(
            source_key=f"scanner-merge-absorbed:{issue.pk}:{keep.pk}"
        )
        assert absorbed.cluster_id == issue.pk
        assert absorbed.before["visible"] is True
        assert absorbed.after["visible"] is False
        events._queue_event(absorbed)
        (resolve,) = _deliveries(absorbed)
        assert resolve.channel_id == events.pagerduty_resolve_channel(
            resolve.pagerduty_connection_id
        )
        with _pagerduty_post() as post:
            events._send_delivery(resolve.id)
        assert _sent(post) == [("resolve", KEY_A)]
        assert post.call_args.kwargs["json"][
            "dedup_key"
        ] == events.pagerduty_dedup_key(pagerduty_rule.id, issue.pk)


@pytest.mark.django_db
class TestPagerDutyDeliveryOutcome:
    def test_a_resolve_keeps_retrying_after_a_trigger_would_give_up(
        self, keyed_routing, pagerduty_connection, pagerduty_rule, issue
    ):
        _page(pagerduty_rule, issue)
        resolved = _resolved(issue)
        events._queue_event(resolved)
        (resolve,) = _deliveries(resolved)
        ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=resolve.pk).update(
            attempts=10
        )

        with _pagerduty_post(side_effect=_http_error(503)):
            events._send_delivery(resolve.id)
        resolve.refresh_from_db()
        assert (resolve.status, resolve.attempts) == (
            FeedAlertDeliveryStatus.RETRY,
            11,
        )
        assert resolve.next_attempt_at is not None

        ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=resolve.pk).update(
            attempts=events._RESOLVE_MAX_ATTEMPTS - 1
        )
        with _pagerduty_post(side_effect=_http_error(503)):
            events._send_delivery(resolve.id)
        resolve.refresh_from_db()
        assert resolve.status == FeedAlertDeliveryStatus.FAILED
        assert resolve.error_code == "http_503"
        # Still marked open: the incident was never resolved.
        assert (
            _state(pagerduty_rule, issue).pagerduty_connection_id
            == pagerduty_connection.id
        )

    def test_a_trigger_still_gives_up_after_five_attempts(self, pagerduty_rule, issue):
        opened = _opened(issue)
        events._queue_event(opened)
        (trigger,) = _deliveries(opened)
        ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=trigger.pk).update(
            attempts=4
        )

        with _pagerduty_post(side_effect=_http_error(503)):
            events._send_delivery(trigger.id)

        trigger.refresh_from_db()
        assert trigger.status == FeedAlertDeliveryStatus.FAILED

    def test_a_trigger_retired_while_sending_stays_retired(
        self, pagerduty_rule, issue
    ):
        opened = _opened(issue)
        events._queue_event(opened)
        (trigger,) = _deliveries(opened)

        def resolve_queued_meanwhile(*args, **kwargs):
            events._retire_unsent_pagerduty(
                pagerduty_rule.id,
                issue.pk,
                trigger.pagerduty_connection_id,
                "superseded_by_resolve",
            )
            return _accepted()

        with _pagerduty_post(side_effect=resolve_queued_meanwhile):
            events._send_delivery(trigger.id)

        trigger.refresh_from_db()
        assert trigger.status == FeedAlertDeliveryStatus.FAILED
        assert trigger.error_code == "superseded_by_resolve"
        assert trigger.sent_at is None

    def test_a_resolve_retired_while_sending_keeps_the_incident_marked_open(
        self, keyed_routing, pagerduty_connection, pagerduty_rule, issue
    ):
        _page(pagerduty_rule, issue)
        resolved = _resolved(issue)
        events._queue_event(resolved)
        (resolve,) = _deliveries(resolved)

        def trigger_queued_meanwhile(*args, **kwargs):
            ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=resolve.pk).update(
                status=FeedAlertDeliveryStatus.FAILED,
                error_code="superseded_by_trigger",
            )
            return _accepted()

        with _pagerduty_post(side_effect=trigger_queued_meanwhile):
            events._send_delivery(resolve.id)

        resolve.refresh_from_db()
        assert resolve.status == FeedAlertDeliveryStatus.FAILED
        assert resolve.error_code == "superseded_by_trigger"
        assert (
            _state(pagerduty_rule, issue).pagerduty_connection_id
            == pagerduty_connection.id
        )

    def test_a_delivery_reclaimed_while_sending_keeps_the_newer_claim(
        self, pagerduty_rule, issue
    ):
        opened = _opened(issue)
        events._queue_event(opened)
        (trigger,) = _deliveries(opened)

        def reclaimed_meanwhile(*args, **kwargs):
            # Another drain took it over as stale and owns the outcome now.
            ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=trigger.pk).update(
                attempts=F("attempts") + 1
            )
            return _accepted()

        with _pagerduty_post(side_effect=reclaimed_meanwhile):
            events._send_delivery(trigger.id)

        trigger.refresh_from_db()
        assert trigger.status == FeedAlertDeliveryStatus.SENDING
        assert trigger.attempts == 2

    def test_a_resolve_rearmed_and_claimed_again_keeps_the_newer_claim(
        self, keyed_routing, pagerduty_connection, pagerduty_rule, issue
    ):
        _page(pagerduty_rule, issue)
        resolved = _resolved(issue)
        events._queue_event(resolved)
        (resolve,) = _deliveries(resolved)

        def rearmed_and_claimed_meanwhile(*args, **kwargs):
            # Failed, re-armed with its attempts reset and claimed again by
            # another drain: the same status and attempt count as this claim.
            ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=resolve.pk).update(
                status=FeedAlertDeliveryStatus.SENDING,
                attempts=1,
                updated_at=timezone.now() + timedelta(seconds=1),
            )
            return _accepted()

        with _pagerduty_post(side_effect=rearmed_and_claimed_meanwhile):
            events._send_delivery(resolve.id)

        resolve.refresh_from_db()
        assert resolve.status == FeedAlertDeliveryStatus.SENDING
        assert resolve.sent_at is None
        assert (
            _state(pagerduty_rule, issue).pagerduty_connection_id
            == pagerduty_connection.id
        )


def _send(delivery, **post_kwargs):
    with _pagerduty_post(**post_kwargs) as post:
        events._send_delivery(delivery.id)
    delivery.refresh_from_db()
    return post


def _age(delivery, hours=7):
    ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=delivery.pk).update(
        updated_at=timezone.now() - timedelta(hours=hours)
    )


@pytest.mark.django_db
class TestPagerDutyIncidentsStayTracked:
    @pytest.fixture(autouse=True)
    def _entitled(self, monkeypatch):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)

    def _update(self, rule, data, organization, workspace, user):
        return rules.update_rule(
            rule_id=rule.id,
            data=data,
            organization=organization,
            workspace=workspace,
            user=user,
        )

    def test_a_new_page_requeues_the_failed_resolve_of_the_old_connection(
        self,
        organization,
        workspace,
        user,
        keyed_routing,
        pagerduty_connection,
        other_pagerduty_connection,
        pagerduty_rule,
        issue,
    ):
        _page(pagerduty_rule, issue)
        self._update(
            pagerduty_rule,
            {"pagerduty_connection_id": str(other_pagerduty_connection.id)},
            organization,
            workspace,
            user,
        )
        (first,) = _resolves(pagerduty_rule)
        _send(first, side_effect=_http_error(400))
        assert first.status == FeedAlertDeliveryStatus.FAILED

        reopened = _opened(issue, "open-again")
        events._queue_event(reopened)

        # The marker moved to the new connection; the incident still open on
        # the old one has a resolve of its own again.
        assert (
            _state(pagerduty_rule, issue).pagerduty_connection_id
            == other_pagerduty_connection.id
        )
        pending = [
            (d.event_id, d.pagerduty_connection_id)
            for d in _resolves(pagerduty_rule)
            if d.status == FeedAlertDeliveryStatus.PENDING
        ]
        assert pending == [(reopened.id, pagerduty_connection.id)]

        # Disabling the rule queues the new incident's resolve on that same
        # event: one resolve per connection, side by side.
        self._update(pagerduty_rule, {"enabled": False}, organization, workspace, user)
        on_event = list(
            ErrorFeedAlertDelivery.no_workspace_objects.filter(
                event=reopened,
                channel_id__startswith=events.PAGERDUTY_RESOLVE_CHANNEL,
            )
        )
        assert {d.pagerduty_connection_id for d in on_event} == {
            pagerduty_connection.id,
            other_pagerduty_connection.id,
        }
        with _pagerduty_post() as post:
            for delivery in on_event:
                events._send_delivery(delivery.id)
        assert sorted(_sent(post)) == sorted([("resolve", KEY_A), ("resolve", KEY_B)])
        assert _state(pagerduty_rule, issue).pagerduty_connection_id is None

    def test_a_resolve_that_ran_out_of_attempts_is_sent_again_later(
        self,
        organization,
        workspace,
        user,
        keyed_routing,
        pagerduty_rule,
        issue,
    ):
        _page(pagerduty_rule, issue)
        rules.delete_rule(
            rule_id=pagerduty_rule.id,
            organization=organization,
            workspace=workspace,
            user=user,
        )
        (resolve,) = _resolves(pagerduty_rule)
        ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=resolve.pk).update(
            attempts=events._RESOLVE_MAX_ATTEMPTS - 1
        )
        _send(resolve, side_effect=_http_error(503))
        assert resolve.status == FeedAlertDeliveryStatus.FAILED

        # Not before the recheck interval has passed.
        assert events._requeue_failed_resolves(timezone.now()) == 0
        _age(resolve)
        assert events._requeue_failed_resolves(timezone.now()) == 1

        resolve.refresh_from_db()
        assert (resolve.status, resolve.attempts, resolve.error_code) == (
            FeedAlertDeliveryStatus.PENDING,
            0,
            "",
        )
        post = _send(resolve)
        assert _sent(post) == [("resolve", KEY_A)]
        assert _state(pagerduty_rule, issue).pagerduty_connection_id is None

    def test_a_newer_page_on_the_connection_leaves_a_failed_resolve_alone(
        self, keyed_routing, pagerduty_rule, issue
    ):
        _page(pagerduty_rule, issue)
        resolved = _resolved(issue)
        events._queue_event(resolved)
        (resolve,) = _deliveries(resolved)
        _send(resolve, side_effect=_http_error(400))
        assert resolve.status == FeedAlertDeliveryStatus.FAILED

        _page(pagerduty_rule, issue, key="open-again")
        _age(resolve)

        assert events._requeue_failed_resolves(timezone.now()) == 0
        resolve.refresh_from_db()
        assert resolve.status == FeedAlertDeliveryStatus.FAILED

    def test_an_incident_the_rule_pages_again_is_left_open_by_the_recheck(
        self,
        organization,
        workspace,
        user,
        keyed_routing,
        pagerduty_connection,
        other_pagerduty_connection,
        pagerduty_rule,
        issue,
    ):
        _page(pagerduty_rule, issue)
        self._update(
            pagerduty_rule,
            {"pagerduty_connection_id": str(other_pagerduty_connection.id)},
            organization,
            workspace,
            user,
        )
        self._update(
            pagerduty_rule,
            {"pagerduty_connection_id": str(pagerduty_connection.id)},
            organization,
            workspace,
            user,
        )
        (resolve,) = _resolves(pagerduty_rule)
        _send(resolve, side_effect=_http_error(400))
        _age(resolve)

        assert events._requeue_failed_resolves(timezone.now()) == 0
        resolve.refresh_from_db()
        assert resolve.status == FeedAlertDeliveryStatus.FAILED
        assert resolve.error_code == "superseded_by_rule"

    def test_event_processing_locks_the_rules_it_pages_from(
        self, pagerduty_rule, issue
    ):
        opened = _opened(issue)
        with CaptureQueriesContext(db_connection) as queries:
            events._queue_event(opened)

        assert any(
            '"tracer_error_feed_alert_rule"' in query["sql"]
            and "FOR UPDATE" in query["sql"]
            for query in queries.captured_queries
        )

    def test_deleting_the_project_resolves_its_incidents(
        self, keyed_routing, observe_project, pagerduty_rule, issue
    ):
        from tracer.models.project import Project
        from tracer.services.project_deletion import soft_delete_projects

        _page(pagerduty_rule, issue)
        soft_delete_projects(Project.objects.filter(pk=observe_project.pk), "observe")

        (resolve,) = _resolves(pagerduty_rule)
        post = _send(resolve)
        assert _sent(post) == [("resolve", KEY_A)]
        assert _state(pagerduty_rule, issue).pagerduty_connection_id is None

    def test_a_page_queued_by_an_older_build_goes_to_the_rules_connection(
        self, keyed_routing, pagerduty_connection, pagerduty_rule, issue
    ):
        opened = _opened(issue)
        events._queue_event(opened)
        (trigger,) = _deliveries(opened)
        # As a build that predates the connection columns writes the rows.
        ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=trigger.pk).update(
            pagerduty_connection=None
        )
        ErrorFeedAlertIssueState.no_workspace_objects.filter(
            rule=pagerduty_rule, cluster=issue
        ).update(pagerduty_connection=None)

        post = _send(trigger)

        assert _sent(post) == [("trigger", KEY_A)]
        assert trigger.status == FeedAlertDeliveryStatus.SENT
        assert trigger.pagerduty_connection_id == pagerduty_connection.id
        assert (
            _state(pagerduty_rule, issue).pagerduty_connection_id
            == pagerduty_connection.id
        )
