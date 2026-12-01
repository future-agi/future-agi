"""PagerDuty as an Error Feed alert channel: page on open, resolve on resolve."""

from unittest.mock import MagicMock, patch

import pytest
import requests

from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services.credentials import CredentialManager
from tracer.models.feed_alert import (
    ErrorFeedAlertDelivery,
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


def _connection(organization, workspace, user, platform, external_name):
    return IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        platform=platform,
        display_name=external_name,
        host_url="https://example.com",
        encrypted_credentials=b"test-credentials",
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
            (pagerduty_rule.id, "pagerduty")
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
