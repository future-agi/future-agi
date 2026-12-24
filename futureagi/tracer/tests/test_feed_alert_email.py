"""Unit coverage for Error Feed email + optional Slack alert destinations."""

from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from django.core import mail

from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from tfc.utils import email_unsubscribe as eu
from tracer.models.feed_alert import (
    DELIVERY_SKIPPED_RULE_DISABLED,
    ErrorFeedAlertDelivery,
    ErrorFeedAlertIssueState,
    ErrorFeedAlertRule,
    ErrorFeedIssueEvent,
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


@pytest.fixture
def slack_connection(organization, workspace, user):
    return IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        platform=IntegrationPlatform.SLACK,
        display_name="Engineering Slack",
        host_url="https://slack.com",
        encrypted_credentials=b"test-credentials",
        external_project_name="T-ALERTS",
        status=ConnectionStatus.ACTIVE,
        backfill_completed=True,
    )


@pytest.fixture
def issue(observe_project):
    return TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="EMAIL-ALERT-1",
        error_type="tool_failure",
        source=ClusterSource.SCANNER,
        issue_group="Tool failures",
        issue_category="Timeout",
        title="Checkout inventory API timed out",
        error_count=4,
        total_events=4,
        unique_traces=3,
        priority=Priority.HIGH,
        status=FeedIssueStatus.ESCALATING,
        severity_assessment_status="assessed",
        severity_source="model",
    )


@pytest.mark.django_db
class TestErrorFeedEmailAlerts:
    def test_create_email_only_rule_without_slack_connection(
        self, monkeypatch, organization, workspace, user, observe_project
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        result = rules.create_rule(
            data={
                "name": "Email-only escalation rule",
                "project_id": str(observe_project.id),
                "trigger_type": FeedAlertTrigger.NEW_ISSUE,
                "slack_enabled": False,
                "email_enabled": True,
                "email_recipients": [" OnCall@Example.com ", "oncall@example.com"],
                "cooldown_seconds": 300,
            },
            organization=organization,
            workspace=workspace,
            user=user,
        )

        assert result["slack_enabled"] is False
        assert result["slack_connection_id"] is None
        assert result["email_enabled"] is True
        assert result["email_recipients"] == ["oncall@example.com"]
        stored = ErrorFeedAlertRule.no_workspace_objects.get(pk=result["id"])
        assert stored.slack_connection is None
        assert stored.email_enabled is True
        assert stored.email_recipients == ["oncall@example.com"]

    def test_create_rejects_neither_slack_nor_email_enabled(
        self, monkeypatch, organization, workspace, user
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        with pytest.raises(
            rules.FeedAlertError, match="Enable at least one notification destination"
        ):
            rules.create_rule(
                data={
                    "name": "Disabled channels",
                    "trigger_type": FeedAlertTrigger.NEW_ISSUE,
                    "slack_enabled": False,
                    "email_enabled": False,
                },
                organization=organization,
                workspace=workspace,
                user=user,
            )

    def test_create_rejects_email_enabled_without_valid_recipients(
        self, monkeypatch, organization, workspace, user
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        with pytest.raises(rules.FeedAlertError, match="Invalid email address"):
            rules.create_rule(
                data={
                    "name": "Bad email",
                    "trigger_type": FeedAlertTrigger.NEW_ISSUE,
                    "slack_enabled": False,
                    "email_enabled": True,
                    "email_recipients": ["not-an-email"],
                },
                organization=organization,
                workspace=workspace,
                user=user,
            )

    def test_test_rule_sends_email_only_notification(
        self, monkeypatch, settings, organization, workspace, user, observe_project
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        settings.FRONTEND_BASE_URL = "https://ui.example.test"
        settings.APP_BASE_URL = "https://api-fallback.example.test"
        mail.outbox = []
        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Email test rule",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=False,
            slack_connection=None,
            slack_channel_id="",
            slack_channel_name="",
            email_enabled=True,
            email_recipients=["alerts@example.com"],
            cooldown_seconds=300,
        )

        result = rules.test_rule(
            rule_id=rule.id,
            organization=organization,
            workspace=workspace,
            user=user,
        )

        assert result == {"sent": True, "slack_ts": ""}
        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert message.to == ["alerts@example.com"]
        assert "[Test] Error Feed alert: Email test rule" in message.subject
        html_body = message.alternatives[0][0]
        assert 'href="https://ui.example.test/dashboard/error-feed/alerts"' in html_body
        assert "Open Error Feed alerts" in html_body
        assert "edit or pause this rule" in html_body
        assert '/dashboard/alerts"' not in html_body
        assert "Open monitor" not in html_body
        assert "adjust thresholds" not in html_body
        assert "https://api-fallback.example.test" not in html_body
        token = parse_qs(
            urlparse(message.extra_headers["List-Unsubscribe"].strip("<>")).query
        )["token"][0]
        link = eu.read_token(token)
        assert link is not None
        assert link.category == eu.ERROR_FEED_ALERTS
        assert link.scope == str(rule.id)

    def test_queue_and_deliver_both_slack_and_email(
        self,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
        issue,
    ):
        mail.outbox = []
        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Dual channel alert",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=True,
            slack_connection=slack_connection,
            slack_channel_id="C99999999",
            slack_channel_name="incidents",
            email_enabled=True,
            email_recipients=["sre@example.com"],
            cooldown_seconds=300,
        )
        events.record_issue_event(
            cluster=issue,
            before=None,
            source_key=f"test-dual:{issue.id}",
        )
        event = ErrorFeedIssueEvent.no_workspace_objects.get(
            source_key=f"test-dual:{issue.id}"
        )
        events._queue_event(event)

        deliveries = list(
            ErrorFeedAlertDelivery.no_workspace_objects.filter(
                rule=rule, event=event
            ).order_by("channel_id")
        )
        assert {d.channel_id for d in deliveries} == {"C99999999", "email"}

        email_delivery = next(d for d in deliveries if d.channel_id == "email")
        events._send_delivery(email_delivery.id)

        email_delivery.refresh_from_db()
        assert email_delivery.status == FeedAlertDeliveryStatus.SENT
        assert email_delivery.sent_at is not None
        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert message.to == ["sre@example.com"]
        token = parse_qs(
            urlparse(message.extra_headers["List-Unsubscribe"].strip("<>")).query
        )["token"][0]
        link = eu.read_token(token)
        assert link is not None
        assert link.category == eu.ERROR_FEED_ALERTS
        assert link.scope == str(rule.id)

    def test_create_rejects_over_recipient_cap_and_low_email_cooldown(
        self, monkeypatch, organization, workspace, user
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        with pytest.raises(rules.FeedAlertError, match="no more than 10 elements"):
            rules.create_rule(
                data={
                    "name": "Too many recipients",
                    "trigger_type": FeedAlertTrigger.NEW_ISSUE,
                    "slack_enabled": False,
                    "email_enabled": True,
                    "email_recipients": [f"u{i}@example.com" for i in range(11)],
                    "cooldown_seconds": 300,
                },
                organization=organization,
                workspace=workspace,
                user=user,
            )

        with pytest.raises(
            rules.FeedAlertError, match="Email alerts require a cooldown"
        ):
            rules.create_rule(
                data={
                    "name": "Zero cooldown email",
                    "trigger_type": FeedAlertTrigger.NEW_ISSUE,
                    "slack_enabled": False,
                    "email_enabled": True,
                    "email_recipients": ["oncall@example.com"],
                    "cooldown_seconds": 0,
                },
                organization=organization,
                workspace=workspace,
                user=user,
            )

    def test_email_delivery_uses_frontend_base_url_and_rule_scoped_unsubscribe(
        self,
        api_client,
        settings,
        organization,
        workspace,
        user,
        observe_project,
        issue,
    ):
        settings.FRONTEND_BASE_URL = "https://ui.example.test"
        settings.APP_BASE_URL = "https://api-fallback.example.test"
        mail.outbox = []

        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Frontend URL + Unsubscribe",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=False,
            slack_connection=None,
            slack_channel_id="",
            slack_channel_name="",
            email_enabled=True,
            email_recipients=["a@example.com", "b@example.com"],
            cooldown_seconds=300,
        )
        events.record_issue_event(
            cluster=issue, before=None, source_key=f"unsub-test:{issue.id}"
        )
        event = ErrorFeedIssueEvent.no_workspace_objects.get(
            source_key=f"unsub-test:{issue.id}"
        )
        events._queue_event(event)
        delivery = ErrorFeedAlertDelivery.no_workspace_objects.get(
            rule=rule, event=event, channel_id="email"
        )

        events._send_delivery(delivery.id)

        assert len(mail.outbox) == 2
        assert {tuple(m.to) for m in mail.outbox} == {
            ("a@example.com",),
            ("b@example.com",),
        }
        for message in mail.outbox:
            assert (
                "https://ui.example.test/dashboard/error-feed/EMAIL-ALERT-1"
                in message.body
            )
            html_body = message.alternatives[0][0]
            assert (
                'href="https://ui.example.test/dashboard/error-feed/EMAIL-ALERT-1"'
                in html_body
            )
            assert "Open issue" in html_body
            assert "Open the issue in Error Feed" in html_body
            assert "adjust thresholds" not in html_body
            assert "https://api-fallback.example.test" not in html_body
            header = message.extra_headers["List-Unsubscribe"]
            token = parse_qs(urlparse(header.strip("<>")).query)["token"][0]
            link = eu.read_token(token)
            assert link is not None
            assert link.category == eu.ERROR_FEED_ALERTS
            assert link.scope == str(rule.id)

        first_msg = next(m for m in mail.outbox if m.to == ["a@example.com"])
        token = parse_qs(
            urlparse(first_msg.extra_headers["List-Unsubscribe"].strip("<>")).query
        )["token"][0]
        link = eu.read_token(token)
        assert link is not None
        assert eu.is_subscribed(link) is True

        confirm = api_client.get(eu.PAGE_PATH, {"token": token})
        assert confirm.status_code == 200
        assert b"Frontend URL + Unsubscribe" in confirm.content

        unsub = api_client.post(
            f"{eu.PAGE_PATH}?token={token}",
            {"List-Unsubscribe": "One-Click"},
            format="multipart",
        )
        assert unsub.status_code == 200
        assert eu.is_subscribed(link) is False
        rule.refresh_from_db()
        assert rule.email_recipients == ["b@example.com"]

        resub = api_client.post(
            f"{eu.PAGE_PATH}?token={token}",
            {"action": "resubscribe"},
            format="multipart",
        )
        assert resub.status_code == 200
        assert b"Can't resubscribe" in resub.content
        rule.refresh_from_db()
        assert rule.email_recipients == ["b@example.com"]

        rule.deleted = True
        rule.save(update_fields=["deleted"])
        gone = api_client.get(eu.PAGE_PATH, {"token": token})
        assert gone.status_code == 200
        assert b"Alert rule deleted" in gone.content

    def test_test_endpoint_is_rate_throttled(
        self,
        monkeypatch,
        settings,
        auth_client,
        organization,
        workspace,
        user,
        observe_project,
    ):
        from django.core.cache import cache

        cache.clear()
        mail.outbox = []
        settings.FRONTEND_BASE_URL = "https://ui.example.test"
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Throttled test rule",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=False,
            slack_connection=None,
            slack_channel_id="",
            slack_channel_name="",
            email_enabled=True,
            email_recipients=["alerts@example.com"],
            cooldown_seconds=300,
        )
        statuses = [
            auth_client.post(
                f"/tracer/alerts/error_feed/{rule.id}/test/", {}, format="json"
            ).status_code
            for _ in range(6)
        ]
        assert statuses[:5] == [200, 200, 200, 200, 200]
        assert statuses[5] == 429
        assert len(mail.outbox) == 5
        last_msg = mail.outbox[-1]
        token = parse_qs(
            urlparse(last_msg.extra_headers["List-Unsubscribe"].strip("<>")).query
        )["token"][0]
        link = eu.read_token(token)
        assert link is not None
        assert link.category == eu.ERROR_FEED_ALERTS
        assert link.scope == str(rule.id)

    def test_last_recipient_unsubscribe_disables_email_only_rule_and_allows_patch(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        issue,
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Solo email rule",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=False,
            slack_connection=None,
            slack_channel_id="",
            slack_channel_name="",
            email_enabled=True,
            email_recipients=["solo@example.com"],
            cooldown_seconds=300,
        )

        link = eu.Link("solo@example.com", eu.ERROR_FEED_ALERTS, str(rule.id))
        assert eu.set_subscribed(link, False) == eu.CHANGED

        rule.refresh_from_db()
        assert rule.email_recipients == []
        assert rule.email_enabled is False
        assert rule.enabled is False

        # Pausing or renaming a paused destinationless rule must succeed.
        paused = rules.update_rule(
            rule_id=rule.id,
            data={"enabled": False, "name": "Paused solo email rule"},
            organization=organization,
            workspace=workspace,
            user=user,
        )
        assert paused["enabled"] is False
        assert paused["email_enabled"] is False
        assert paused["name"] == "Paused solo email rule"

        # Re-enabling without configuring a destination stays rejected.
        with pytest.raises(
            rules.FeedAlertError, match="Enable at least one notification destination"
        ):
            rules.update_rule(
                rule_id=rule.id,
                data={"enabled": True},
                organization=organization,
                workspace=workspace,
                user=user,
            )

        # An enabled destinationless rule creates no state or delivery.
        ErrorFeedAlertRule.no_workspace_objects.filter(pk=rule.pk).update(enabled=True)
        event = ErrorFeedIssueEvent.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            cluster=issue,
            event_kind="new_issue",
            source_key=f"unsub-empty:{issue.id}",
            before={},
            after=events.issue_snapshot(issue),
        )
        events._queue_event(event)
        event.refresh_from_db()
        assert event.processed_at is not None
        assert not ErrorFeedAlertDelivery.no_workspace_objects.filter(
            rule=rule
        ).exists()
        assert not ErrorFeedAlertIssueState.no_workspace_objects.filter(
            rule=rule
        ).exists()
        ErrorFeedAlertRule.no_workspace_objects.filter(pk=rule.pk).update(enabled=False)

        # Re-adding a recipient and re-enabling restores the rule cleanly.
        restored = rules.update_rule(
            rule_id=rule.id,
            data={
                "enabled": True,
                "email_enabled": True,
                "email_recipients": ["replacement@example.com"],
            },
            organization=organization,
            workspace=workspace,
            user=user,
        )
        assert restored["enabled"] is True
        assert restored["email_enabled"] is True
        assert restored["email_recipients"] == ["replacement@example.com"]

    def test_last_recipient_unsubscribe_on_dual_channel_rule_keeps_slack_enabled(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Dual channel unsubscribe",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=True,
            slack_connection=slack_connection,
            slack_channel_id="C99999999",
            slack_channel_name="incidents",
            email_enabled=True,
            email_recipients=["solo@example.com"],
            cooldown_seconds=300,
        )

        link = eu.Link("solo@example.com", eu.ERROR_FEED_ALERTS, str(rule.id))
        assert eu.set_subscribed(link, False) == eu.CHANGED

        rule.refresh_from_db()
        assert rule.email_recipients == []
        assert rule.email_enabled is False
        assert rule.slack_enabled is True
        assert rule.enabled is True

        paused = rules.update_rule(
            rule_id=rule.id,
            data={"enabled": False},
            organization=organization,
            workspace=workspace,
            user=user,
        )
        assert paused["enabled"] is False
        assert paused["slack_enabled"] is True
        assert paused["email_enabled"] is False

    def test_pause_patch_succeeds_for_legacy_rule_with_empty_email_recipients(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Legacy empty email rule",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=False,
            slack_connection=None,
            slack_channel_id="",
            slack_channel_name="",
            email_enabled=True,
            email_recipients=[],
            cooldown_seconds=300,
        )

        paused = rules.update_rule(
            rule_id=rule.id,
            data={"enabled": False},
            organization=organization,
            workspace=workspace,
            user=user,
        )
        assert paused["enabled"] is False

        with pytest.raises(
            rules.FeedAlertError, match="Add at least one email recipient"
        ):
            rules.update_rule(
                rule_id=rule.id,
                data={"enabled": True},
                organization=organization,
                workspace=workspace,
                user=user,
            )

    def test_email_delivery_without_cluster_id_links_to_error_feed_alerts(
        self,
        organization,
        workspace,
        user,
        observe_project,
        issue,
        settings,
    ):
        settings.FRONTEND_BASE_URL = "https://ui.example.test"
        settings.APP_BASE_URL = "https://api-fallback.example.test"
        mail.outbox = []
        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Fallback rules link",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=False,
            slack_connection=None,
            slack_channel_id="",
            slack_channel_name="",
            email_enabled=True,
            email_recipients=["alerts@example.com"],
            cooldown_seconds=300,
        )
        events.record_issue_event(
            cluster=issue, before=None, source_key=f"no-cluster:{issue.id}"
        )
        event = ErrorFeedIssueEvent.no_workspace_objects.get(
            source_key=f"no-cluster:{issue.id}"
        )
        event.after = {k: v for k, v in event.after.items() if k != "cluster_id"}
        event.save(update_fields=["after"])
        events._queue_event(event)
        delivery = ErrorFeedAlertDelivery.no_workspace_objects.get(
            rule=rule, event=event, channel_id="email"
        )

        events._send_delivery(delivery.id)

        assert len(mail.outbox) == 1
        html_body = mail.outbox[0].alternatives[0][0]
        assert 'href="https://ui.example.test/dashboard/error-feed/alerts"' in html_body
        assert "Open Error Feed alerts" in html_body
        assert "edit or pause this rule" in html_body
        assert "Open the issue in Error Feed" not in html_body

    def test_email_delivery_without_base_url_falls_back_to_monitor_copy(
        self,
        organization,
        workspace,
        user,
        observe_project,
        issue,
        settings,
    ):
        settings.FRONTEND_BASE_URL = ""
        settings.APP_BASE_URL = ""
        mail.outbox = []
        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="No base URL fallback",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=False,
            slack_connection=None,
            slack_channel_id="",
            slack_channel_name="",
            email_enabled=True,
            email_recipients=["alerts@example.com"],
            cooldown_seconds=300,
        )
        events.record_issue_event(
            cluster=issue, before=None, source_key=f"no-base:{issue.id}"
        )
        event = ErrorFeedIssueEvent.no_workspace_objects.get(
            source_key=f"no-base:{issue.id}"
        )
        events._queue_event(event)
        delivery = ErrorFeedAlertDelivery.no_workspace_objects.get(
            rule=rule, event=event, channel_id="email"
        )

        events._send_delivery(delivery.id)

        assert len(mail.outbox) == 1
        html_body = mail.outbox[0].alternatives[0][0]
        assert "Open monitor" in html_body
        assert "adjust thresholds" in html_body
        assert "Open the issue in Error Feed" not in html_body
        assert "edit or pause this rule" not in html_body

    def test_dual_channel_rule_reports_failed_slack_when_email_sent(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
        issue,
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Dual channel health",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=True,
            slack_connection=slack_connection,
            slack_channel_id="C99999999",
            slack_channel_name="incidents",
            email_enabled=True,
            email_recipients=["alerts@example.com"],
            cooldown_seconds=300,
        )
        event = ErrorFeedIssueEvent.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            cluster=issue,
            event_kind="new_issue",
            source_key=f"dual-health:{issue.id}",
            before={},
            after=events.issue_snapshot(issue),
        )
        slack_delivery = ErrorFeedAlertDelivery.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            rule=rule,
            event=event,
            cluster=issue,
            channel_id=rule.slack_channel_id,
            status=FeedAlertDeliveryStatus.FAILED,
            error_code="channel_not_found",
        )
        email_delivery = ErrorFeedAlertDelivery.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            rule=rule,
            event=event,
            cluster=issue,
            channel_id=events.EMAIL_DELIVERY_CHANNEL_ID,
            status=FeedAlertDeliveryStatus.SENT,
            error_code="",
        )
        ErrorFeedAlertDelivery.no_workspace_objects.filter(
            pk=email_delivery.pk
        ).update(created_at=slack_delivery.created_at + timedelta(seconds=1))

        detail = rules.get_rule(
            rule_id=rule.id, organization=organization, workspace=workspace
        )
        listed = rules.list_rules(organization=organization, workspace=workspace)
        listed_rule = next(item for item in listed if item["id"] == str(rule.id))

        assert detail["health"] == "failed"
        assert detail["failure_reason"] == "channel_not_found"
        assert listed_rule["health"] == "failed"
        assert listed_rule["failure_reason"] == "channel_not_found"

    def test_newer_successful_event_clears_older_slack_failure(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
        issue,
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Dual channel recovery",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=True,
            slack_connection=slack_connection,
            slack_channel_id="C99999999",
            slack_channel_name="incidents",
            email_enabled=True,
            email_recipients=["alerts@example.com"],
            cooldown_seconds=300,
        )
        older_event = ErrorFeedIssueEvent.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            cluster=issue,
            event_kind="new_issue",
            source_key=f"older-fail:{issue.id}",
            before={},
            after=events.issue_snapshot(issue),
        )
        older_slack = ErrorFeedAlertDelivery.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            rule=rule,
            event=older_event,
            cluster=issue,
            channel_id=rule.slack_channel_id,
            status=FeedAlertDeliveryStatus.FAILED,
            error_code="channel_not_found",
        )
        older_email = ErrorFeedAlertDelivery.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            rule=rule,
            event=older_event,
            cluster=issue,
            channel_id=events.EMAIL_DELIVERY_CHANNEL_ID,
            status=FeedAlertDeliveryStatus.SENT,
            error_code="",
        )
        newer_event = ErrorFeedIssueEvent.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            cluster=issue,
            event_kind="new_issue",
            source_key=f"newer-ok:{issue.id}",
            before={},
            after=events.issue_snapshot(issue),
        )
        newer_slack = ErrorFeedAlertDelivery.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            rule=rule,
            event=newer_event,
            cluster=issue,
            channel_id=rule.slack_channel_id,
            status=FeedAlertDeliveryStatus.SENT,
            error_code="",
        )
        newer_email = ErrorFeedAlertDelivery.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            rule=rule,
            event=newer_event,
            cluster=issue,
            channel_id=events.EMAIL_DELIVERY_CHANNEL_ID,
            status=FeedAlertDeliveryStatus.SENT,
            error_code="",
        )
        base_time = older_slack.created_at
        ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=older_email.pk).update(
            created_at=base_time + timedelta(seconds=1)
        )
        ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=newer_slack.pk).update(
            created_at=base_time + timedelta(seconds=10)
        )
        ErrorFeedAlertDelivery.no_workspace_objects.filter(pk=newer_email.pk).update(
            created_at=base_time + timedelta(seconds=11)
        )

        detail = rules.get_rule(
            rule_id=rule.id, organization=organization, workspace=workspace
        )
        assert detail["health"] == "healthy"
        assert detail["failure_reason"] is None

    def test_paused_rule_delivery_is_skipped_not_failed(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
        issue,
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Paused rule skip",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=True,
            slack_connection=slack_connection,
            slack_channel_id="C99999999",
            slack_channel_name="incidents",
            email_enabled=True,
            email_recipients=["alerts@example.com"],
            cooldown_seconds=300,
        )
        events.record_issue_event(
            cluster=issue, before=None, source_key=f"paused-skip:{issue.id}"
        )
        event = ErrorFeedIssueEvent.no_workspace_objects.get(
            source_key=f"paused-skip:{issue.id}"
        )
        events._queue_event(event)
        deliveries = list(
            ErrorFeedAlertDelivery.no_workspace_objects.filter(
                rule=rule, event=event
            )
        )
        assert len(deliveries) == 2

        ErrorFeedAlertRule.no_workspace_objects.filter(pk=rule.pk).update(enabled=False)
        for delivery in deliveries:
            events._send_delivery(delivery.id)
            delivery.refresh_from_db()
            assert delivery.status == FeedAlertDeliveryStatus.FAILED
            assert delivery.error_code == DELIVERY_SKIPPED_RULE_DISABLED

        detail = rules.get_rule(
            rule_id=rule.id, organization=organization, workspace=workspace
        )
        assert detail["health"] == "healthy"
        assert detail["failure_reason"] is None

    def test_inactive_slack_connection_still_reports_failed(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
        issue,
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        rule = ErrorFeedAlertRule.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            project=observe_project,
            name="Inactive Slack rule",
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            slack_enabled=True,
            slack_connection=slack_connection,
            slack_channel_id="C99999999",
            slack_channel_name="incidents",
            email_enabled=False,
            email_recipients=[],
            cooldown_seconds=300,
        )
        events.record_issue_event(
            cluster=issue, before=None, source_key=f"inactive-slack:{issue.id}"
        )
        event = ErrorFeedIssueEvent.no_workspace_objects.get(
            source_key=f"inactive-slack:{issue.id}"
        )
        events._queue_event(event)
        delivery = ErrorFeedAlertDelivery.no_workspace_objects.get(
            rule=rule, event=event, channel_id=rule.slack_channel_id
        )

        IntegrationConnection.no_workspace_objects.filter(
            pk=slack_connection.pk
        ).update(deleted=True)
        events._send_delivery(delivery.id)
        delivery.refresh_from_db()

        assert delivery.status == FeedAlertDeliveryStatus.FAILED
        assert delivery.error_code == "rule_or_integration_unavailable"

        detail = rules.get_rule(
            rule_id=rule.id, organization=organization, workspace=workspace
        )
        assert detail["health"] == "failed"
        assert detail["failure_reason"] == "rule_or_integration_unavailable"
