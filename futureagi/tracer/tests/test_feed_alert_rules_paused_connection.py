"""An Error Feed alert rule stays editable when its references become unavailable.

Pausing a Slack connection, or deleting the rule's project, does not lock the
rule: it can still be renamed, turned off, refiltered or given a new cooldown
while it keeps that connection, channel and project. Creating a rule, turning
one back on, or choosing a new connection or channel still needs an active
Slack connection and an available project, and so does sending a test.
"""

import uuid

import pytest

from ai_tools.tools.tracing.error_feed_alert_rules import _error_result
from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from tracer.models.feed_alert import ErrorFeedAlertRule
from tracer.models.project import Project
from tracer.services.feed_alerts import rules
from tracer.tests import test_feed_alerts as feed_alerts

slack_connection = feed_alerts.slack_connection
pytestmark = pytest.mark.django_db

INACTIVE = [ConnectionStatus.PAUSED, ConnectionStatus.ERROR]
EDITS = [
    {"name": "Renamed"},
    {"enabled": False},
    {"filters": {"sources": ["scanner"]}},
    {"cooldown_seconds": 900},
]
EDIT_IDS = ["rename", "turn-off", "refilter", "cooldown"]


@pytest.fixture(autouse=True)
def _entitled(monkeypatch):
    monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)


@pytest.fixture
def rule(organization, workspace, user, observe_project, slack_connection):
    return feed_alerts._rule(
        organization, workspace, user, slack_connection, observe_project
    )


def _set_status(connection, status):
    IntegrationConnection.no_workspace_objects.filter(pk=connection.pk).update(
        status=status
    )


def _remove(connection):
    IntegrationConnection.no_workspace_objects.filter(pk=connection.pk).update(
        deleted=True
    )


def _delete_project(project):
    Project.no_workspace_objects.filter(pk=project.pk).update(deleted=True)


def _turn_off(rule):
    ErrorFeedAlertRule.no_workspace_objects.filter(pk=rule.pk).update(enabled=False)


def _stored(rule):
    return ErrorFeedAlertRule.no_workspace_objects.get(pk=rule.pk)


def _update(rule, data, organization, workspace, user):
    return rules.update_rule(
        rule_id=rule.id,
        data=data,
        organization=organization,
        workspace=workspace,
        user=user,
    )


def _paused_connection(organization, workspace, user):
    return IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        platform=IntegrationPlatform.SLACK,
        display_name="Paused Slack",
        host_url="https://slack.com",
        encrypted_credentials=b"test-credentials",
        external_project_name=f"T-{uuid.uuid4().hex[:8]}",
        status=ConnectionStatus.PAUSED,
        backfill_completed=True,
    )


@pytest.mark.parametrize("status", INACTIVE, ids=["paused", "error"])
@pytest.mark.parametrize("edit", EDITS, ids=EDIT_IDS)
def test_a_rule_keeping_an_inactive_connection_can_be_edited(
    organization, workspace, user, rule, slack_connection, status, edit
):
    _set_status(slack_connection, status)

    updated = _update(rule, edit, organization, workspace, user)

    stored = _stored(rule)
    for field, value in edit.items():
        assert updated[field] == value
        assert getattr(stored, field) == value
    assert stored.slack_connection_id == slack_connection.id
    assert stored.slack_channel_id == "C0123456789"


@pytest.mark.parametrize("edit", EDITS, ids=EDIT_IDS)
def test_a_rule_keeping_its_deleted_project_can_be_edited(
    organization, workspace, user, observe_project, rule, edit
):
    _delete_project(observe_project)

    updated = _update(rule, edit, organization, workspace, user)

    stored = _stored(rule)
    for field, value in edit.items():
        assert updated[field] == value
        assert getattr(stored, field) == value
    assert stored.project_id == observe_project.id


@pytest.mark.parametrize("status", INACTIVE, ids=["paused", "error"])
def test_a_full_form_edit_resending_the_same_references_is_kept(
    organization, workspace, user, observe_project, rule, slack_connection, status
):
    _set_status(slack_connection, status)
    _delete_project(observe_project)
    edit = {
        "name": "Full form edit",
        "project_id": str(observe_project.id),
        "slack_connection_id": str(slack_connection.id),
        "slack_channel_id": "C0123456789",
    }

    updated = _update(rule, edit, organization, workspace, user)

    assert updated["name"] == "Full form edit"
    stored = _stored(rule)
    assert stored.project_id == observe_project.id
    assert stored.slack_connection_id == slack_connection.id
    assert stored.slack_channel_id == "C0123456789"


def test_a_turned_off_rule_can_be_edited_while_its_connection_is_paused(
    organization, workspace, user, rule, slack_connection
):
    _turn_off(rule)
    _set_status(slack_connection, ConnectionStatus.PAUSED)

    updated = _update(rule, {"name": "Renamed"}, organization, workspace, user)

    assert updated["name"] == "Renamed"
    stored = _stored(rule)
    assert stored.name == "Renamed"
    assert stored.enabled is False


def test_turning_a_rule_back_on_needs_an_active_connection(
    organization, workspace, user, rule, slack_connection
):
    _turn_off(rule)
    _set_status(slack_connection, ConnectionStatus.PAUSED)

    with pytest.raises(rules.FeedAlertError, match="active Slack") as error:
        _update(rule, {"enabled": True}, organization, workspace, user)

    assert error.value.status_code == 400
    assert _stored(rule).enabled is False
    _set_status(slack_connection, ConnectionStatus.ACTIVE)
    reenabled = _update(rule, {"enabled": True}, organization, workspace, user)
    assert reenabled["enabled"] is True


def test_turning_a_rule_back_on_needs_its_project(
    organization, workspace, user, observe_project, rule
):
    _turn_off(rule)
    _delete_project(observe_project)

    with pytest.raises(rules.FeedAlertError) as error:
        _update(rule, {"enabled": True}, organization, workspace, user)

    assert (error.value.status_code, error.value.field) == (404, "project_id")
    assert _stored(rule).enabled is False


def test_a_new_channel_on_a_paused_connection_is_refused(
    organization, workspace, user, rule, slack_connection
):
    _set_status(slack_connection, ConnectionStatus.PAUSED)

    with pytest.raises(rules.FeedAlertError, match="active Slack"):
        _update(
            rule, {"slack_channel_id": "C0999999999"}, organization, workspace, user
        )

    assert _stored(rule).slack_channel_id == "C0123456789"


def test_a_rule_cannot_move_to_a_paused_connection(
    organization, workspace, user, rule, slack_connection
):
    # A workspace keeps one live Slack connection, so the rule's own one is
    # removed before the paused one is added.
    _remove(slack_connection)
    paused = _paused_connection(organization, workspace, user)

    with pytest.raises(rules.FeedAlertError, match="active Slack") as error:
        _update(
            rule,
            {"slack_connection_id": str(paused.id)},
            organization,
            workspace,
            user,
        )

    assert error.value.status_code == 400
    assert _stored(rule).slack_connection_id == slack_connection.id


def test_a_new_rule_cannot_use_a_paused_connection(
    organization, workspace, user, observe_project
):
    paused = _paused_connection(organization, workspace, user)

    with pytest.raises(rules.FeedAlertError, match="active Slack"):
        rules.create_rule(
            data=feed_alerts._payload(paused, observe_project),
            organization=organization,
            workspace=workspace,
            user=user,
        )


def test_a_test_send_through_a_paused_connection_is_refused(
    organization, workspace, user, rule, slack_connection
):
    _set_status(slack_connection, ConnectionStatus.PAUSED)

    with pytest.raises(rules.FeedAlertError, match="active Slack"):
        rules.test_rule(
            rule_id=rule.id,
            organization=organization,
            workspace=workspace,
            user=user,
        )


def test_falcon_reports_a_missing_project_as_the_project():
    error = rules.FeedAlertError(
        "Project is not available in this workspace.", 404, "project_id"
    )

    result = _error_result(error)

    assert result.is_error
    assert "Project is not available in this workspace." in result.content
    assert "alert rule" not in result.content
    rule_missing = _error_result(rules.FeedAlertError("Alert rule not found.", 404))
    assert "Error Feed alert rule" in rule_missing.content
