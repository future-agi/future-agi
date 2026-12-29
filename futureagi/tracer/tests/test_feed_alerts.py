"""Unit and API integration coverage for Error Feed Slack alert rules."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from tracer.models.feed_alert import (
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
from tracer.views.alerts import _error_response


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
        cluster_id="ALERT-1",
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


def _payload(slack_connection, observe_project, **overrides):
    payload = {
        "name": "Critical payment errors",
        "enabled": True,
        "project_id": str(observe_project.id),
        "trigger_type": FeedAlertTrigger.SEVERITY_REACHED,
        "severity_threshold": "high",
        "filters": {"sources": ["scanner"]},
        "slack_connection_id": str(slack_connection.id),
        "slack_channel_id": "C0123456789",
        "cooldown_seconds": 300,
    }
    payload.update(overrides)
    return payload


def _rule(
    organization, workspace, user, slack_connection, observe_project, **overrides
):
    values = {
        "organization": organization,
        "workspace": workspace,
        "created_by": user,
        "project": observe_project,
        "name": "Alert rule",
        "trigger_type": FeedAlertTrigger.NEW_ISSUE,
        "trigger_value": None,
        "slack_connection": slack_connection,
        "slack_channel_id": "C0123456789",
        "slack_channel_name": "production-alerts",
        "cooldown_seconds": 300,
    }
    values.update(overrides)
    return ErrorFeedAlertRule.no_workspace_objects.create(**values)


@pytest.mark.django_db
class TestAlertRuleService:
    def test_create_requires_reconnection_when_public_channel_join_scope_is_missing(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
    ):
        from integrations.services.slack_service import SlackApiError

        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            rules.CredentialManager, "decrypt", lambda value: {"bot_token": "xoxb-test"}
        )
        with patch(
            "integrations.services.slack_service.SlackService.validate_channel",
            side_effect=SlackApiError("missing_scope"),
        ) as validate:
            with pytest.raises(rules.FeedAlertError, match="Reconnect Slack") as error:
                rules.create_rule(
                    data=_payload(slack_connection, observe_project),
                    organization=organization,
                    workspace=workspace,
                    user=user,
                )

        assert error.value.status_code == 409
        assert validate.call_args.kwargs == {"join_public": True}
        assert not ErrorFeedAlertRule.no_workspace_objects.filter(
            organization=organization, workspace=workspace
        ).exists()

    def test_create_validates_channel_and_persists_tenant_scoped_rule(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            rules.CredentialManager, "decrypt", lambda value: {"bot_token": "xoxb-test"}
        )
        with patch(
            "integrations.services.slack_service.SlackService.validate_channel",
            return_value={"id": "C0123456789", "name": "production-alerts"},
        ) as validate:
            result = rules.create_rule(
                data=_payload(slack_connection, observe_project),
                organization=organization,
                workspace=workspace,
                user=user,
            )

        stored = ErrorFeedAlertRule.no_workspace_objects.get(pk=result["id"])
        assert stored.organization_id == organization.id
        assert stored.workspace_id == workspace.id
        assert stored.project_id == observe_project.id
        assert stored.slack_channel_name == "production-alerts"
        validate.assert_called_once()

    def test_create_rejects_unknown_filter_before_a_rule_is_written(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        payload = _payload(
            slack_connection, observe_project, filters={"unknown": ["x"]}
        )

        with pytest.raises(rules.FeedAlertError, match="Unsupported Error Feed filter"):
            rules.create_rule(
                data=payload, organization=organization, workspace=workspace, user=user
            )

        assert not ErrorFeedAlertRule.no_workspace_objects.exists()

    def test_update_never_exposes_a_rule_from_another_workspace(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
    ):
        from accounts.models.workspace import Workspace

        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        other_workspace = Workspace.objects.create(
            name="Other alerts",
            organization=organization,
            created_by=user,
            is_active=True,
        )
        other_rule = _rule(
            organization, other_workspace, user, slack_connection, observe_project
        )

        with pytest.raises(rules.FeedAlertError) as exc:
            rules.update_rule(
                rule_id=other_rule.id,
                data={"name": "attempted takeover"},
                organization=organization,
                workspace=workspace,
                user=user,
            )

        assert exc.value.status_code == 404
        other_rule.refresh_from_db()
        assert other_rule.name == "Alert rule"

    def test_test_rule_posts_to_the_selected_channel(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            rules.CredentialManager, "decrypt", lambda value: {"bot_token": "xoxb-test"}
        )
        rule = _rule(
            organization,
            workspace,
            user,
            slack_connection,
            observe_project,
            name="Ops & <!channel>",
        )
        with (
            patch(
                "integrations.services.slack_service.SlackService.validate_channel",
                return_value={"name": "production-alerts"},
            ),
            patch(
                "integrations.services.slack_service.SlackService.post_message",
                return_value={"ts": "123.456"},
            ) as post,
        ):
            result = rules.test_rule(
                rule_id=rule.id,
                organization=organization,
                workspace=workspace,
                user=user,
            )

        assert result == {"sent": True, "slack_ts": "123.456"}
        assert post.call_args.args[1:] == (
            "C0123456789",
            "[Test] Error Feed alert: Ops &amp; &lt;!channel&gt;",
        )


def test_rule_serializer_keys_invalid_occurrence_threshold():
    serializer = rules.FeedAlertRuleSerializer(
        data={
            "name": "Critical issues",
            "trigger_type": "occurrences_crossed",
            "occurrence_threshold": 0,
            "slack_connection_id": "0050b1f4-0b65-4787-bd3f-f4ad4b61e661",
            "slack_channel_id": "C0123456789",
        },
        context={"organization": object(), "workspace": object(), "current": None},
    )
    assert not serializer.is_valid()
    assert list(serializer.errors) == ["occurrence_threshold"]


def test_rule_serializer_exposes_typed_thresholds():
    rule = SimpleNamespace(
        id=uuid.uuid4(),
        name="Occurrence alert",
        enabled=True,
        project_id=None,
        trigger_type=FeedAlertTrigger.OCCURRENCES_CROSSED,
        trigger_value=7,
        filters={},
        slack_connection_id=uuid.uuid4(),
        slack_channel_id="C0123456789",
        slack_channel_name="production-alerts",
        cooldown_seconds=300,
        last_triggered_at=None,
        created_at=timezone.now(),
        updated_at=timezone.now(),
    )
    data = rules.serialize_rule(rule)
    assert data["occurrence_threshold"] == 7
    assert data["project_name"] is None
    assert "severity_threshold" not in data
    assert "trigger_value" not in data


def test_rule_serializer_exposes_project_name():
    project_id = uuid.uuid4()
    rule = SimpleNamespace(
        id=uuid.uuid4(),
        name="Project scoped alert",
        enabled=True,
        project_id=project_id,
        project=SimpleNamespace(name="Checkout bot"),
        trigger_type=FeedAlertTrigger.NEW_ISSUE,
        trigger_value=None,
        filters={},
        slack_connection_id=uuid.uuid4(),
        slack_channel_id="C0123456789",
        slack_channel_name="production-alerts",
        cooldown_seconds=300,
        last_triggered_at=None,
        created_at=timezone.now(),
        updated_at=timezone.now(),
    )
    data = rules.serialize_rule(rule)
    assert data["project_id"] == str(project_id)
    assert data["project_name"] == "Checkout bot"


def test_rule_serializer_maps_occurrence_threshold_to_stored_value(monkeypatch):
    connection_id = uuid.uuid4()
    connection = SimpleNamespace(id=connection_id)
    monkeypatch.setattr(rules, "_project", lambda *args: None)
    monkeypatch.setattr(rules, "_connection", lambda *args: connection)
    monkeypatch.setattr(rules, "_channel", lambda *args, **kwargs: "production-alerts")
    values = rules._validated(
        {
            "name": "Occurrence alert",
            "trigger_type": "occurrences_crossed",
            "occurrence_threshold": 7,
            "slack_connection_id": str(connection_id),
            "slack_channel_id": "C0123456789",
        },
        organization=object(),
        workspace=object(),
    )
    assert values["trigger_value"] == 7
    assert "occurrence_threshold" not in values


def test_alert_field_error_uses_common_envelope():
    response = _error_response(
        rules.FeedAlertError("Choose a Slack channel.", field="slack_channel_id")
    )
    assert response.status_code == 400
    assert response.data["attr"] == "slack_channel_id"
    assert response.data["details"] == {"slack_channel_id": ["Choose a Slack channel."]}


def test_rule_serializer_validates_and_represents_a_rule(monkeypatch):
    project = object()
    connection = SimpleNamespace(id=uuid.UUID("0050b1f4-0b65-4787-bd3f-f4ad4b61e661"))
    monkeypatch.setattr(rules, "_project", lambda *_: project)
    monkeypatch.setattr(rules, "_connection", lambda *_: connection)
    monkeypatch.setattr(rules, "_channel", lambda *_args, **_kwargs: "alerts")
    data = {
        "name": "Critical issues",
        "trigger_type": "new_issue",
        "filters": {"severities": ["critical"]},
        "slack_connection_id": str(connection.id),
        "slack_channel_id": "C0123456789",
    }
    values = rules._validated(data, organization=object(), workspace=object())
    assert values["project"] is project
    assert values["slack_connection"] is connection
    assert values["slack_channel_name"] == "alerts"
    assert values["filters"] == {"severities": ["critical"]}


class TestAlertPredicate:
    def test_matches_threshold_transition_and_filters(self):
        rule = SimpleNamespace(
            trigger_type=FeedAlertTrigger.SEVERITY_REACHED,
            trigger_value="high",
            filters={"sources": ["scanner"], "issue_categories": ["Timeout"]},
        )
        event = SimpleNamespace(
            event_kind="issue_changed",
            before={"severity": "medium", "severity_source": "model"},
            after={
                "visible": True,
                "severity": "high",
                "severity_source": "model",
                "source": "scanner",
                "issue_category": "Timeout",
            },
        )
        assert events._matches(rule, event)
        event.after["source"] = "eval"
        assert not events._matches(rule, event)

    @pytest.mark.parametrize(
        ("trigger_type", "trigger_value", "event_kind", "before", "after", "expected"),
        [
            (
                FeedAlertTrigger.NEW_ISSUE,
                None,
                "new_issue",
                {},
                {"status": "for_review"},
                True,
            ),
            (
                FeedAlertTrigger.NEW_ISSUE,
                None,
                "issue_changed",
                {"status": "for_review"},
                {"status": "for_review"},
                False,
            ),
            (
                FeedAlertTrigger.ESCALATING,
                None,
                "new_issue",
                {},
                {"status": "escalating"},
                False,
            ),
            (
                FeedAlertTrigger.ESCALATING,
                None,
                "issue_changed",
                {"status": "for_review"},
                {"status": "escalating"},
                True,
            ),
            (
                FeedAlertTrigger.ESCALATING,
                None,
                "issue_changed",
                {"status": "escalating"},
                {"status": "escalating"},
                False,
            ),
            (
                FeedAlertTrigger.OCCURRENCES_CROSSED,
                5,
                "issue_changed",
                {"occurrences": 4},
                {"occurrences": 5},
                True,
            ),
            (
                FeedAlertTrigger.OCCURRENCES_CROSSED,
                5,
                "issue_changed",
                {"occurrences": 5},
                {"occurrences": 6},
                False,
            ),
            (
                FeedAlertTrigger.SEVERITY_REACHED,
                "high",
                "new_issue",
                {},
                {"severity": "high", "severity_source": "default"},
                False,
            ),
            (
                FeedAlertTrigger.SEVERITY_REACHED,
                "high",
                "issue_changed",
                {"severity": "medium", "severity_source": "default"},
                {"severity": "high", "severity_source": "llm"},
                True,
            ),
        ],
    )
    def test_trigger_boundaries(
        self, trigger_type, trigger_value, event_kind, before, after, expected
    ):
        rule = SimpleNamespace(
            trigger_type=trigger_type, trigger_value=trigger_value, filters={}
        )
        event = SimpleNamespace(
            event_kind=event_kind, before=before, after={"visible": True, **after}
        )
        assert events._matches(rule, event) is expected

    @pytest.mark.parametrize(
        ("severities", "event_kind", "before", "after", "expected"),
        [
            # Placeholder snapshot at publish: never checked against the filter.
            (
                ["critical"],
                "new_issue",
                {},
                {"severity": "medium", "severity_source": "default"},
                False,
            ),
            (
                ["medium"],
                "new_issue",
                {},
                {"severity": "medium", "severity_source": "default"},
                False,
            ),
            # First grade of the issue.
            (
                ["critical"],
                "issue_changed",
                {"severity": "medium", "severity_source": "default"},
                {"severity": "critical", "severity_source": "llm"},
                True,
            ),
            (
                ["critical"],
                "issue_changed",
                {"severity": "medium", "severity_source": "default"},
                {"severity": "low", "severity_source": "llm"},
                False,
            ),
            (
                ["critical"],
                "issue_changed",
                {"severity": "medium", "severity_source": "default"},
                {"severity": "critical", "severity_source": "manual"},
                True,
            ),
            # Still unassessed (e.g. insufficient evidence).
            (
                ["medium"],
                "issue_changed",
                {"severity": "medium", "severity_source": "default"},
                {"severity": "medium", "severity_source": "default"},
                False,
            ),
            # A later regrade is not a new issue.
            (
                ["critical"],
                "issue_changed",
                {"severity": "high", "severity_source": "llm"},
                {"severity": "critical", "severity_source": "llm"},
                False,
            ),
            # Issues created with a real grade match at once.
            (
                ["high"],
                "new_issue",
                {},
                {"severity": "high", "severity_source": "legacy"},
                True,
            ),
            # Without a severity filter the rule fires at publish.
            (
                [],
                "new_issue",
                {},
                {"severity": "medium", "severity_source": "default"},
                True,
            ),
            (
                [],
                "issue_changed",
                {"severity": "medium", "severity_source": "default"},
                {"severity": "critical", "severity_source": "llm"},
                False,
            ),
        ],
    )
    def test_new_issue_severity_filter_waits_for_the_first_grade(
        self, severities, event_kind, before, after, expected
    ):
        rule = SimpleNamespace(
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
            trigger_value=None,
            filters={"severities": severities} if severities else {},
        )
        event = SimpleNamespace(
            event_kind=event_kind, before=before, after={"visible": True, **after}
        )
        assert events._matches(rule, event) is expected

    def test_invisible_issue_never_matches(self):
        rule = SimpleNamespace(
            trigger_type=FeedAlertTrigger.NEW_ISSUE, trigger_value=None, filters={}
        )
        event = SimpleNamespace(
            event_kind="new_issue", before={}, after={"visible": False}
        )
        assert not events._matches(rule, event)

    def test_slack_message_escapes_issue_text_and_links_to_feed(self, settings):
        settings.APP_BASE_URL = "https://app.example.test"
        delivery = SimpleNamespace(
            event=SimpleNamespace(
                event_kind="new_issue",
                created_at=timezone.now(),
                after={
                    "title": "A <secret> & failure",
                    "cluster_id": "S-123",
                    "severity": "high",
                    "status": "escalating",
                    "occurrences": 4,
                },
                project=SimpleNamespace(name="Project & team"),
            ),
            rule=SimpleNamespace(
                name="Critical errors", get_trigger_type_display=lambda: "New issue"
            ),
        )
        fallback, blocks = events._message(delivery)
        assert (
            fallback
            == ":red_circle: Error Feed: A &lt;secret&gt; &amp; failure (Project &amp; team, high)"
        )
        body = blocks[0]["text"]["text"]
        assert (
            "<https://app.example.test/dashboard/error-feed/S-123|*A &lt;secret&gt; &amp; failure*>"
            in body
        )
        assert "State: *Escalating*" in body
        assert "Severity: *High*" in body
        assert "First seen: *<!date^" in body
        assert "Open issue in Error Feed" in blocks[1]["text"]["text"]
        assert "Project: *Project &amp; team*" in blocks[2]["elements"][0]["text"]
        assert (
            "Alert: <https://app.example.test/dashboard/error-feed/alerts|Critical errors>"
            in blocks[2]["elements"][0]["text"]
        )
        assert "Short ID: `S-123`" in blocks[2]["elements"][0]["text"]
        assert "A <secret>" not in body


class TestAlertRuleValidation:
    def test_trigger_requires_compatible_value(self):
        with pytest.raises(rules.FeedAlertError, match="severity threshold"):
            rules._validate_trigger(FeedAlertTrigger.SEVERITY_REACHED, None)
        with pytest.raises(rules.FeedAlertError, match="does not take a value"):
            rules._validate_trigger(FeedAlertTrigger.NEW_ISSUE, "critical")
        with pytest.raises(rules.FeedAlertError, match="Occurrence threshold"):
            rules._validate_trigger(FeedAlertTrigger.OCCURRENCES_CROSSED, True)

    def test_filters_reject_unknown_predicates(self):
        with pytest.raises(rules.FeedAlertError, match="Unsupported Error Feed filter"):
            rules._validate_filters({"trace_input": ["secret"]})


@pytest.mark.django_db
class TestAlertEventPipeline:
    def test_record_and_queue_are_idempotent_and_apply_cooldown(
        self, organization, workspace, user, observe_project, slack_connection, issue
    ):
        rule = _rule(organization, workspace, user, slack_connection, observe_project)
        events.record_issue_event(
            cluster=issue, before=None, source_key="issue-created:1"
        )
        events.record_issue_event(
            cluster=issue, before=None, source_key="issue-created:1"
        )
        event = ErrorFeedIssueEvent.no_workspace_objects.get(
            source_key="issue-created:1"
        )
        assert ErrorFeedIssueEvent.no_workspace_objects.count() == 1

        events._queue_event(event)
        events._queue_event(event)
        assert (
            ErrorFeedAlertDelivery.no_workspace_objects.filter(
                rule=rule, event=event
            ).count()
            == 1
        )
        assert (
            ErrorFeedIssueEvent.no_workspace_objects.get(pk=event.pk).processed_at
            is not None
        )

        next_event = ErrorFeedIssueEvent.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            cluster=issue,
            event_kind="new_issue",
            source_key="issue-created:2",
            before={},
            after=events.issue_snapshot(issue),
        )
        events._queue_event(next_event)
        assert (
            ErrorFeedAlertDelivery.no_workspace_objects.filter(rule=rule).count() == 1
        )
        state = ErrorFeedAlertIssueState.no_workspace_objects.get(
            rule=rule, cluster=issue
        )
        assert state.last_event_id == event.id

    def test_new_issue_severity_filter_fires_on_the_graded_issue(
        self, organization, workspace, user, observe_project, slack_connection, issue
    ):
        critical = _rule(
            organization,
            workspace,
            user,
            slack_connection,
            observe_project,
            filters={"severities": ["critical"]},
            cooldown_seconds=0,
        )
        medium = _rule(
            organization,
            workspace,
            user,
            slack_connection,
            observe_project,
            filters={"severities": ["medium"]},
            cooldown_seconds=0,
        )
        issue.priority = Priority.MEDIUM
        issue.severity_source = "default"
        issue.save(update_fields=["priority", "severity_source"])
        events.record_issue_event(cluster=issue, before=None, source_key="publish:1")
        before = events.issue_snapshot(issue)
        issue.priority = Priority.URGENT
        issue.severity_source = "llm"
        issue.save(update_fields=["priority", "severity_source"])
        events.record_issue_event(cluster=issue, before=before, source_key="grade:1")
        assert not ErrorFeedIssueEvent.no_workspace_objects.filter(
            source_key="publish:1"
        ).exists()
        events._queue_event(
            ErrorFeedIssueEvent.no_workspace_objects.get(source_key="grade:1")
        )

        delivery = ErrorFeedAlertDelivery.no_workspace_objects.get(rule=critical)
        assert delivery.event.source_key == "grade:1"
        assert "Severity: *Critical*" in events._message(delivery)[1][0]["text"]["text"]
        assert not ErrorFeedAlertDelivery.no_workspace_objects.filter(
            rule=medium
        ).exists()

    def test_occurrence_threshold_fires_once_when_the_count_falls_and_returns(
        self, organization, workspace, user, observe_project, slack_connection, issue
    ):
        rule = _rule(
            organization,
            workspace,
            user,
            slack_connection,
            observe_project,
            trigger_type=FeedAlertTrigger.OCCURRENCES_CROSSED,
            trigger_value=100,
            cooldown_seconds=0,
        )
        snapshot = events.issue_snapshot(issue)

        def crossing(key, before, after):
            return ErrorFeedIssueEvent.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                project=observe_project,
                cluster=issue,
                event_kind="issue_changed",
                source_key=key,
                before={**snapshot, "occurrences": before},
                after={**snapshot, "occurrences": after},
            )

        # 99 -> 100 fires. A re-eval retires a member (99) and assign brings it
        # back (100): the same threshold must not fire again.
        for key, before, after in (
            ("up-1", 99, 100),
            ("down", 100, 99),
            ("up-2", 99, 100),
        ):
            events._queue_event(crossing(key, before, after))

        assert (
            ErrorFeedAlertDelivery.no_workspace_objects.filter(rule=rule).count() == 1
        )
        state = ErrorFeedAlertIssueState.no_workspace_objects.get(
            rule=rule, cluster=issue
        )
        assert state.occurrences_high_water == 100

    def test_delivery_retries_transient_slack_failures_then_sends(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
        issue,
    ):
        rule = _rule(organization, workspace, user, slack_connection, observe_project)
        event = ErrorFeedIssueEvent.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            cluster=issue,
            event_kind="new_issue",
            source_key="delivery:1",
            before={},
            after=events.issue_snapshot(issue),
        )
        delivery = ErrorFeedAlertDelivery.no_workspace_objects.create(
            rule=rule,
            event=event,
            cluster=issue,
            channel_id=rule.slack_channel_id,
            next_attempt_at=timezone.now(),
        )
        monkeypatch.setattr(
            events.CredentialManager,
            "decrypt",
            lambda value: {"bot_token": "xoxb-test"},
        )
        from integrations.services.slack_service import SlackApiError

        with patch(
            "integrations.services.slack_service.SlackService.post_message",
            side_effect=SlackApiError("ratelimited", retry_after=90),
        ):
            events._send_delivery(delivery.id)
        delivery.refresh_from_db()
        assert delivery.status == FeedAlertDeliveryStatus.RETRY
        assert delivery.attempts == 1
        assert delivery.next_attempt_at is not None

        with patch(
            "integrations.services.slack_service.SlackService.post_message",
            return_value={"ts": "99.1"},
        ) as post:
            events._send_delivery(delivery.id)
        delivery.refresh_from_db()
        rule.refresh_from_db()
        assert delivery.status == FeedAlertDeliveryStatus.SENT
        assert delivery.slack_ts == "99.1"
        assert rule.last_triggered_at is not None
        post.assert_called_once()

    def test_record_skips_changes_no_rule_can_match(
        self, organization, workspace, user, observe_project, slack_connection, issue
    ):
        _rule(
            organization,
            workspace,
            user,
            slack_connection,
            observe_project,
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
        )
        before = {**events.issue_snapshot(issue), "occurrences": 5}
        issue.error_count = 6
        issue.save(update_fields=["error_count"])

        events.record_issue_event(
            cluster=issue, before=before, source_key="occ-no-match:5-6"
        )
        assert ErrorFeedIssueEvent.no_workspace_objects.count() == 0

        _rule(
            organization,
            workspace,
            user,
            slack_connection,
            observe_project,
            name="Occ 6",
            trigger_type=FeedAlertTrigger.OCCURRENCES_CROSSED,
            trigger_value=6,
        )
        events.record_issue_event(
            cluster=issue, before=before, source_key="occ-match:5-6"
        )
        assert ErrorFeedIssueEvent.no_workspace_objects.count() == 1

        before_six = {**events.issue_snapshot(issue), "occurrences": 6}
        issue.error_count = 7
        issue.save(update_fields=["error_count"])
        events.record_issue_event(
            cluster=issue, before=before_six, source_key="occ-no-cross:6-7"
        )
        assert ErrorFeedIssueEvent.no_workspace_objects.count() == 1

    def test_drain_processes_backlog_beyond_one_batch(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
        issue,
    ):
        rule = _rule(
            organization,
            workspace,
            user,
            slack_connection,
            observe_project,
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
        )
        snapshot = events.issue_snapshot(issue)
        ErrorFeedIssueEvent.no_workspace_objects.bulk_create(
            [
                ErrorFeedIssueEvent(
                    organization=organization,
                    workspace=workspace,
                    project=observe_project,
                    cluster=issue,
                    event_kind="issue_changed",
                    source_key=f"backlog:{idx}",
                    before=snapshot,
                    after=snapshot,
                )
                for idx in range(250)
            ]
        )
        new_event = ErrorFeedIssueEvent.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            cluster=issue,
            event_kind="new_issue",
            source_key="backlog:new-issue",
            before={},
            after=snapshot,
        )
        monkeypatch.setattr(events, "_send_delivery", lambda delivery_id: None)

        events.drain_feed_alerts._original_func()

        assert (
            ErrorFeedIssueEvent.no_workspace_objects.filter(
                processed_at__isnull=True
            ).count()
            == 0
        )
        assert ErrorFeedAlertDelivery.no_workspace_objects.filter(
            rule=rule, event=new_event
        ).exists()

    def test_drain_steps_past_failing_event(
        self,
        monkeypatch,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
        issue,
    ):
        rule = _rule(
            organization,
            workspace,
            user,
            slack_connection,
            observe_project,
            trigger_type=FeedAlertTrigger.NEW_ISSUE,
        )
        snapshot = events.issue_snapshot(issue)
        created = ErrorFeedIssueEvent.no_workspace_objects.bulk_create(
            [
                ErrorFeedIssueEvent(
                    organization=organization,
                    workspace=workspace,
                    project=observe_project,
                    cluster=issue,
                    event_kind="issue_changed",
                    source_key=f"fail-step:{idx}",
                    before=snapshot,
                    after=snapshot,
                )
                for idx in range(150)
            ]
        )
        failing_id = created[10].id
        due_delivery = ErrorFeedAlertDelivery.no_workspace_objects.create(
            rule=rule,
            event=created[0],
            cluster=issue,
            channel_id=rule.slack_channel_id,
            status=FeedAlertDeliveryStatus.PENDING,
            next_attempt_at=timezone.now(),
        )
        real_queue = events._queue_event

        def _flaky_queue(event):
            if event.id == failing_id:
                raise RuntimeError("boom")
            return real_queue(event)

        sent = []
        monkeypatch.setattr(events, "_queue_event", _flaky_queue)
        monkeypatch.setattr(
            events, "_send_delivery", lambda delivery_id: sent.append(delivery_id)
        )

        events.drain_feed_alerts._original_func()

        unprocessed = list(
            ErrorFeedIssueEvent.no_workspace_objects.filter(
                processed_at__isnull=True
            ).values_list("id", flat=True)
        )
        assert unprocessed == [failing_id]
        assert due_delivery.id in sent


@pytest.mark.api
@pytest.mark.django_db
class TestCentralAlertAPI:
    def test_metric_kind_uses_same_central_crud_without_error_feed_entitlement(
        self, monkeypatch, auth_client, observe_project
    ):
        from tracer.models.monitor import UserAlertMonitor

        monkeypatch.setattr(
            "tfc.ee_gating.check_ee_can_create", lambda *args, **kwargs: None
        )
        created = auth_client.post(
            "/tracer/alerts/",
            {
                "kind": "metric",
                "name": "Latency threshold",
                "project": str(observe_project.id),
                "metric_type": "span_response_time",
                "threshold_type": "static",
                "threshold_operator": "greater_than",
                "critical_threshold_value": 1,
                "notification_emails": ["alerts@example.com"],
            },
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        alert_id = created.json()["result"]["id"]
        assert created.json()["result"]["kind"] == "metric"

        listed = auth_client.get("/tracer/alerts/?kind=metric")
        assert [row["id"] for row in listed.json()["result"]["alerts"]] == [alert_id]
        patched = auth_client.patch(
            f"/tracer/alerts/metric/{alert_id}/", {"enabled": False}, format="json"
        )
        assert patched.status_code == status.HTTP_200_OK
        assert UserAlertMonitor.no_workspace_objects.get(pk=alert_id).is_mute

        removed = auth_client.delete(f"/tracer/alerts/metric/{alert_id}/")
        assert removed.status_code == status.HTTP_200_OK
        assert not UserAlertMonitor.no_workspace_objects.filter(pk=alert_id).exists()

    def test_metric_kind_refused_at_plan_limit_counts_whole_org(
        self, auth_client, organization, user, observe_project
    ):
        from tfc.ee_gating import FeatureUnavailable
        from tracer.models.monitor import UserAlertMonitor
        from tracer.tests.test_monitor import (
            create_other_workspace_project_and_monitor,
        )

        create_other_workspace_project_and_monitor(organization, user)
        observed_counts = []

        def _enforce_limit(resource, *, org_id, current_count):
            observed_counts.append(current_count)
            if current_count >= 1:
                raise FeatureUnavailable("monitors", detail="Monitor limit reached.")

        with patch("tfc.ee_gating.check_ee_can_create", side_effect=_enforce_limit):
            response = auth_client.post(
                "/tracer/alerts/",
                {
                    "kind": "metric",
                    "name": "Limit metric alert",
                    "project": str(observe_project.id),
                    "metric_type": "span_response_time",
                    "threshold_type": "static",
                    "threshold_operator": "greater_than",
                    "critical_threshold_value": 1,
                    "notification_emails": ["alerts@example.com"],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert observed_counts == [1]
        assert (
            UserAlertMonitor.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 1
        )

    def test_error_feed_options_return_only_workspace_projects(
        self, monkeypatch, auth_client, observe_project
    ):
        monkeypatch.setattr(
            "tfc.ee_gating.check_ee_feature", lambda *args, **kwargs: None
        )
        response = auth_client.get("/tracer/alerts/options/?kind=error_feed")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert [str(project["id"]) for project in result["projects"]] == [
            str(observe_project.id)
        ]
        assert {trigger["value"] for trigger in result["triggers"]} == {
            "new_issue",
            "severity_reached",
            "escalating",
            "occurrences_crossed",
        }

    def test_error_feed_alert_crud_and_test_use_one_central_route(
        self,
        monkeypatch,
        auth_client,
        organization,
        workspace,
        user,
        observe_project,
        slack_connection,
    ):
        monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            rules.CredentialManager, "decrypt", lambda value: {"bot_token": "xoxb-test"}
        )
        with patch(
            "integrations.services.slack_service.SlackService.validate_channel",
            return_value={"name": "production-alerts"},
        ):
            created = auth_client.post(
                "/tracer/alerts/",
                {"kind": "error_feed", **_payload(slack_connection, observe_project)},
                format="json",
            )
        assert created.status_code == status.HTTP_201_CREATED
        alert_id = created.json()["result"]["id"]
        assert created.json()["result"]["severity_threshold"] == "high"
        assert created.json()["result"]["project_name"] == observe_project.name

        listed = auth_client.get("/tracer/alerts/?kind=error_feed")
        assert listed.status_code == status.HTTP_200_OK
        listed_alerts = listed.json()["result"]["alerts"]
        assert [row["id"] for row in listed_alerts] == [alert_id]
        assert listed_alerts[0]["project_name"] == observe_project.name

        threshold_update = auth_client.patch(
            f"/tracer/alerts/error_feed/{alert_id}/",
            {"trigger_type": "occurrences_crossed", "occurrence_threshold": 7},
            format="json",
        )
        assert threshold_update.status_code == status.HTTP_200_OK
        assert threshold_update.json()["result"]["occurrence_threshold"] == 7
        assert "severity_threshold" not in threshold_update.json()["result"]

        updated = auth_client.patch(
            f"/tracer/alerts/error_feed/{alert_id}/", {"enabled": False}, format="json"
        )
        assert updated.status_code == status.HTTP_200_OK
        assert updated.json()["result"]["enabled"] is False

        with (
            patch(
                "integrations.services.slack_service.SlackService.validate_channel",
                return_value={"name": "production-alerts"},
            ),
            patch(
                "integrations.services.slack_service.SlackService.post_message",
                return_value={"ts": "1.2"},
            ),
        ):
            tested = auth_client.post(
                f"/tracer/alerts/error_feed/{alert_id}/test/", {}, format="json"
            )
        assert tested.status_code == status.HTTP_200_OK
        assert tested.json()["result"]["sent"] is True

        deleted = auth_client.delete(f"/tracer/alerts/error_feed/{alert_id}/")
        assert deleted.status_code == status.HTTP_200_OK
        assert deleted.json()["result"]["deleted"] is True

    def test_error_feed_alert_creation_requires_authentication(
        self, api_client, observe_project, slack_connection
    ):
        response = api_client.post(
            "/tracer/alerts/",
            {"kind": "error_feed", **_payload(slack_connection, observe_project)},
            format="json",
        )
        assert response.status_code in {
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        }
