"""Tracing tools that write need write access to the caller's workspace.

Every tool under ``ai_tools.tools.tracing`` that stores, changes or sends
anything asks ``User.can_write_to_workspace`` about the context's workspace
before its first change. A workspace viewer still reads a trace there, but
each writing tool refuses the viewer and nothing is stored, changed or sent.
A workspace member or admin still writes, and a context with no workspace
writes nothing.

These run on the real database; the span store, Slack and the OAuth state
store are stubs.
"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ai_tools.registry import registry
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_trace, make_trace_error_analysis
from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services import slack_oauth
from integrations.services.slack_service import SlackService
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.feed_alert import ErrorFeedAlertRule, FeedAlertTrigger
from tracer.models.trace_error_analysis import TraceErrorAnalysis, TraceErrorDetail
from tracer.services.feed_alerts import rules
from tracer.tests._falcon_analysis import finding_params, install_reader, score_params

CHANNEL_ID = "C0123456789"

ROLES = {
    "viewer": (
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.VIEWER,
        OrganizationRoles.WORKSPACE_VIEWER,
        Level.WORKSPACE_VIEWER,
    ),
    "member": (
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    ),
    "admin": (
        OrganizationRoles.ADMIN,
        Level.ADMIN,
        OrganizationRoles.WORKSPACE_ADMIN,
        Level.WORKSPACE_ADMIN,
    ),
}

# Every tool under ai_tools.tools.tracing that writes, with its arguments.
WRITE_TOOLS = {
    "submit_trace_finding": lambda t: finding_params(t.trace_id),
    "submit_trace_scores": lambda t: score_params(t.trace_id),
    "create_error_feed_alert_rule": lambda t: {
        "name": "New alert rule",
        "trigger_type": "new_issue",
        "slack_connection_id": str(t.connection.id),
        "slack_channel_id": CHANNEL_ID,
    },
    "update_error_feed_alert_rule": lambda t: {
        "rule_id": str(t.rule.id),
        "name": "Renamed alert rule",
    },
    "delete_error_feed_alert_rule": lambda t: {"rule_id": str(t.rule.id)},
    "test_error_feed_alert_rule": lambda t: {"rule_id": str(t.rule.id)},
    "start_slack_alert_install": lambda t: {},
}
WRITE_TOOL_NAMES = list(WRITE_TOOLS)

# The shared service each alert tool calls, which also checks write access.
SERVICES = {
    "create_error_feed_alert_rule": (rules, "create_rule"),
    "update_error_feed_alert_rule": (rules, "update_rule"),
    "delete_error_feed_alert_rule": (rules, "delete_rule"),
    "test_error_feed_alert_rule": (rules, "test_rule"),
}


@pytest.fixture
def targets(tool_context, monkeypatch, settings):
    """What each writing tool would write to, in the context's workspace.

    A trace with an analysis, readable through the span store stub, and an
    alert rule on an active Slack connection. Slack, the OAuth state store and
    scoring's follow-up work are stubs. Each shared service the alert tools
    call is wrapped, so a test can tell whether a call reached it.
    """
    trace = make_trace(tool_context)
    trace_id = str(trace.id)
    install_reader(monkeypatch, trace.project, trace_id)
    analysis = make_trace_error_analysis(tool_context, trace=trace)

    followups = []
    for path in (
        "tracer.queries.deep_analysis_state.clear",
        "tracer.queries.error_analysis.TraceErrorAnalysisDB"
        ".ingest_trace_error_embeddings",
        "tracer.tasks.error_analysis.cluster_project_errors.delay",
    ):
        call = Mock()
        monkeypatch.setattr(path, call)
        followups.append(call)

    monkeypatch.setattr(rules, "check_ee_feature", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        rules.CredentialManager, "decrypt", lambda value: {"bot_token": "xoxb-test"}
    )
    channel = {"id": CHANNEL_ID, "name": "production-alerts"}
    monkeypatch.setattr(SlackService, "validate_channel", Mock(return_value=channel))
    post = Mock(return_value={"ts": "123.456"})
    monkeypatch.setattr(SlackService, "post_message", post)

    settings.SLACK_CLIENT_ID = "test-client-id"
    settings.SLACK_CLIENT_SECRET = "test-client-value"
    settings.SLACK_REDIRECT_URI = "https://app.example.test/slack/callback/"
    settings.APP_BASE_URL = "https://app.example.test"
    issue_state = Mock(return_value="signed-state")
    monkeypatch.setattr(slack_oauth, "issue_state", issue_state)

    services = {}
    for tool_name, (module, attribute) in SERVICES.items():
        spy = Mock(wraps=getattr(module, attribute))
        monkeypatch.setattr(module, attribute, spy)
        services[tool_name] = spy

    connection = IntegrationConnection.no_workspace_objects.create(
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        created_by=tool_context.user,
        platform=IntegrationPlatform.SLACK,
        display_name="Engineering Slack",
        host_url="https://slack.com",
        encrypted_credentials=b"test-credentials",
        external_project_name="T-ALERTS",
        status=ConnectionStatus.ACTIVE,
        backfill_completed=True,
    )
    rule = ErrorFeedAlertRule.no_workspace_objects.create(
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        created_by=tool_context.user,
        name="Alert rule",
        trigger_type=FeedAlertTrigger.NEW_ISSUE,
        trigger_value=None,
        slack_connection=connection,
        slack_channel_id=CHANNEL_ID,
        slack_channel_name="production-alerts",
        cooldown_seconds=300,
    )
    return SimpleNamespace(
        trace_id=trace_id,
        analysis=analysis,
        connection=connection,
        rule=rule,
        followups=followups,
        post=post,
        issue_state=issue_state,
        services=services,
    )


def _caller(tool_context, role):
    """``tool_context`` for a new user with ``role`` in its organization and
    workspace."""
    from accounts.tests.test_rbac_regressions import _make_workspace_user

    org_role, org_level, ws_role, ws_level = ROLES[role]
    user = _make_workspace_user(
        tool_context.organization,
        tool_context.workspace,
        org_role=org_role,
        org_level=org_level,
        ws_role=ws_role,
        ws_level=ws_level,
        prefix=f"trace-tools-{role}",
    )
    caller = replace(tool_context, user=user)
    assert user.can_access_workspace(caller.workspace)
    assert user.can_write_to_workspace(caller.workspace) == (role != "viewer")
    return caller


def _call(tool_name, params, context, entry):
    """Through ``run`` (transport layers) or ``execute`` (native callers)."""
    if entry == "run":
        return run_tool(tool_name, params, context)
    tool = registry.get(tool_name)
    return tool.execute(tool.input_model(**params), context)


def _stored():
    """Every row a writing tool here could add or change."""
    return [
        list(model._base_manager.order_by("pk").values())
        for model in (TraceErrorAnalysis, TraceErrorDetail, ErrorFeedAlertRule)
    ]


def _assert_untouched(targets, before):
    """Nothing was stored, changed or sent, and no shared service was reached."""
    assert _stored() == before
    targets.post.assert_not_called()
    targets.issue_state.assert_not_called()
    for call in targets.followups:
        call.assert_not_called()
    for spy in targets.services.values():
        spy.assert_not_called()


def _assert_written(tool_name, result, targets, caller):
    """What a successful call of ``tool_name`` by ``caller`` wrote."""
    spy = targets.services.get(tool_name)
    if spy is not None:
        spy.assert_called_once()
        assert spy.call_args.kwargs["user"] == caller.user
        assert spy.call_args.kwargs["workspace"] == caller.workspace
    live_rule = ErrorFeedAlertRule.no_workspace_objects.filter(
        pk=targets.rule.pk, deleted=False
    )
    if tool_name == "submit_trace_finding":
        assert result.data["status"] == "accepted"
        analysis_id = result.data["analysis_id"]
        assert TraceErrorDetail.objects.filter(analysis_id=analysis_id).count() == 1
    elif tool_name == "submit_trace_scores":
        assert result.data["analysis_id"] == str(targets.analysis.pk)
        targets.analysis.refresh_from_db()
        assert targets.analysis.insights == "Requesting project only"
        for call in targets.followups:
            call.assert_called_once()
    elif tool_name == "create_error_feed_alert_rule":
        created = ErrorFeedAlertRule.no_workspace_objects.get(
            pk=result.data["rule"]["id"]
        )
        assert created.workspace_id == caller.workspace.id
        assert created.created_by_id == caller.user.id
    elif tool_name == "update_error_feed_alert_rule":
        assert live_rule.get().name == "Renamed alert rule"
    elif tool_name == "delete_error_feed_alert_rule":
        assert not live_rule.exists()
    elif tool_name == "test_error_feed_alert_rule":
        targets.post.assert_called_once()
        assert targets.post.call_args.args[1] == CHANNEL_ID
    else:
        # No install is started: only the in-app page is returned.
        targets.issue_state.assert_not_called()
        url = result.data["integrations_url"]
        assert url == "https://app.example.test/dashboard/settings/integrations"
        assert set(result.data) == {"integrations_url"}
        assert url in result.content
        assert "state=" not in result.content


@pytest.mark.parametrize("entry", ["run", "execute"])
@pytest.mark.parametrize("tool_name", WRITE_TOOL_NAMES)
def test_a_workspace_viewer_reads_the_trace_but_every_writing_tool_refuses(
    tool_context,
    targets,
    tool_name,
    entry,
):
    viewer = _caller(tool_context, "viewer")
    read = run_tool(
        "read_trace_span",
        {"trace_id": targets.trace_id, "span_id": "shared-span"},
        viewer,
    )
    assert not read.is_error, read.content
    assert "Own evidence" in read.content
    before = _stored()

    result = _call(tool_name, WRITE_TOOLS[tool_name](targets), viewer, entry)

    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    _assert_untouched(targets, before)


@pytest.mark.parametrize("role", ["member", "admin"])
@pytest.mark.parametrize("tool_name", WRITE_TOOL_NAMES)
def test_a_workspace_member_or_admin_still_writes(
    tool_context,
    targets,
    tool_name,
    role,
):
    caller = _caller(tool_context, role)

    result = run_tool(tool_name, WRITE_TOOLS[tool_name](targets), caller)

    assert not result.is_error, result.content
    _assert_written(tool_name, result, targets, caller)


@pytest.mark.parametrize("entry", ["run", "execute"])
@pytest.mark.parametrize("tool_name", WRITE_TOOL_NAMES)
def test_a_context_without_a_workspace_writes_nothing(
    tool_context,
    targets,
    tool_name,
    entry,
):
    # The same user writes with the workspace in place.
    assert tool_context.user.can_write_to_workspace(tool_context.workspace)
    caller = replace(tool_context, workspace=None)
    before = _stored()

    result = _call(tool_name, WRITE_TOOLS[tool_name](targets), caller, entry)

    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    _assert_untouched(targets, before)
