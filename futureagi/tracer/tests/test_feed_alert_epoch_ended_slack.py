"""Unit tests for posting Error Feed Slack thread notices when an epoch ends."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from integrations.models import ConnectionStatus, IntegrationPlatform
from integrations.services.slack_service import SlackService
from simulate.models import AgentFixCandidate, AgentFixRun
from simulate.services.agent_fix_notify import notify_fix_run_completed
from tracer.services.feed_alerts.events import (
    _active_slack_connection,
    _epoch_ended_slack_line,
    notify_issue_epoch_ended,
)

EVENTS_MOD = "tracer.services.feed_alerts.events"
NOTIFY_MOD = "simulate.services.agent_fix_notify"
SLACK_MOD = "integrations.services.slack_service"


def _fake_qs(items: list[object]) -> MagicMock:
    qs = MagicMock()
    qs.select_related.return_value = qs
    qs.filter.return_value = qs
    qs.exclude.return_value = qs
    qs.order_by.return_value = qs
    qs.__getitem__.return_value = items
    return qs


def _cluster(**overrides: object) -> SimpleNamespace:
    defaults: dict[str, object] = {
        "id": uuid4(),
        "project_id": uuid4(),
        "project": SimpleNamespace(organization_id=uuid4(), workspace_id=uuid4()),
        "status": "open",
        "priority": 3,
        "severity_assessment_status": "assessed",
        "severity_source": "model",
        "source": "production",
        "issue_group": "runtime",
        "issue_category": "timeout",
        "error_count": 5,
        "title": "Timeout in worker",
        "error_type": "TimeoutError",
        "cluster_id": "CL-1",
        "deleted": False,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_slack_service_post_message_includes_thread_ts_when_provided() -> None:
    svc = SlackService()
    with (
        patch.object(svc, "validate_channel"),
        patch(
            f"{SLACK_MOD}.slack_api", return_value={"channel": "C1", "ts": "2.0"}
        ) as api,
    ):
        svc.post_message({"bot_token": "tok"}, "C1", "hello", thread_ts="1.0")
        svc.post_message({"bot_token": "tok"}, "C1", "plain")

    first_payload = api.call_args_list[0].kwargs["payload"]
    second_payload = api.call_args_list[1].kwargs["payload"]
    assert first_payload["thread_ts"] == "1.0"
    assert "thread_ts" not in second_payload


def test_epoch_ended_slack_line_escapes_mrkdwn_link_urls() -> None:
    line = _epoch_ended_slack_line(
        ending="Ready <now>",
        pr_url="https://example.com/pr/1?a=1&b=<x>|inject",
        epoch_url="https://example.com/e/2?k=v&c=>y|",
        epoch_label="Epoch 4",
    )
    assert "Epoch 4 ended: Ready &lt;now&gt;" in line
    assert "<https://example.com/pr/1?a=1&amp;b=&lt;x&gt;%7Cinject|View PR>" in line
    assert "<https://example.com/e/2?k=v&amp;c=&gt;y%7C|View epoch>" in line


def test_active_slack_connection_enforces_tenant_and_status_filters() -> None:
    org_id = uuid4()
    ws_id = uuid4()
    conn_id = uuid4()
    rule = SimpleNamespace(
        slack_connection_id=conn_id,
        organization_id=org_id,
        workspace_id=ws_id,
    )
    expected = SimpleNamespace(id=conn_id)
    mgr = MagicMock()
    mgr.filter.return_value.first.return_value = expected

    with patch(
        f"{EVENTS_MOD}.IntegrationConnection",
        SimpleNamespace(no_workspace_objects=mgr),
    ):
        result = _active_slack_connection(rule)

    assert result is expected
    mgr.filter.assert_called_once_with(
        pk=conn_id,
        organization_id=org_id,
        workspace_id=ws_id,
        platform=IntegrationPlatform.SLACK,
        status=ConnectionStatus.ACTIVE,
        deleted=False,
    )


def test_notify_issue_epoch_ended_posts_reply_to_alert_slack_thread() -> None:
    cluster = _cluster()
    rule = SimpleNamespace(
        slack_connection_id=uuid4(),
        organization_id=cluster.project.organization_id,
        workspace_id=cluster.project.workspace_id,
        filters={},
    )
    delivery = SimpleNamespace(rule=rule, channel_id="C_ALERTS", slack_ts="1700.42")
    conn = SimpleNamespace(encrypted_credentials=b"enc")
    slack_svc = MagicMock()

    with (
        patch(
            f"{EVENTS_MOD}.ErrorFeedAlertDelivery",
            SimpleNamespace(no_workspace_objects=_fake_qs([delivery])),
        ),
        patch(f"{EVENTS_MOD}._active_slack_connection", return_value=conn),
        patch(
            f"{EVENTS_MOD}.CredentialManager.decrypt",
            return_value={"bot_token": "x"},
        ),
        patch(f"{SLACK_MOD}.SlackService", return_value=slack_svc),
    ):
        sent = notify_issue_epoch_ended(
            cluster=cluster,
            ending="Ready for review",
            epoch_url="https://app.example.com/epochs/1",
            pr_url="https://github.com/org/repo/pull/42",
            epoch_label="Epoch 3",
        )

    assert sent is True
    slack_svc.post_message.assert_called_once()
    args = slack_svc.post_message.call_args.args
    kwargs = slack_svc.post_message.call_args.kwargs
    assert args[1] == "C_ALERTS"
    assert kwargs["thread_ts"] == "1700.42"
    assert "Epoch 3 ended: Ready for review" in args[2]
    assert "<https://github.com/org/repo/pull/42|View PR>" in args[2]
    assert "<https://app.example.com/epochs/1|View epoch>" in args[2]


def test_notify_issue_epoch_ended_falls_back_to_matching_rule_channel() -> None:
    cluster = _cluster(source="production", status="open")
    rule = SimpleNamespace(
        slack_connection_id=uuid4(),
        slack_channel_id="C_RULE",
        organization_id=cluster.project.organization_id,
        workspace_id=cluster.project.workspace_id,
        filters={"sources": ["production"]},
    )
    conn = SimpleNamespace(encrypted_credentials=b"enc")
    slack_svc = MagicMock()

    with (
        patch(
            f"{EVENTS_MOD}.ErrorFeedAlertDelivery",
            SimpleNamespace(no_workspace_objects=_fake_qs([])),
        ),
        patch(
            f"{EVENTS_MOD}.ErrorFeedAlertRule",
            SimpleNamespace(no_workspace_objects=_fake_qs([rule])),
        ),
        patch(f"{EVENTS_MOD}._active_slack_connection", return_value=conn),
        patch(
            f"{EVENTS_MOD}.CredentialManager.decrypt",
            return_value={"bot_token": "x"},
        ),
        patch(f"{SLACK_MOD}.SlackService", return_value=slack_svc),
    ):
        sent = notify_issue_epoch_ended(
            cluster=cluster,
            ending="No safe improvement",
            epoch_url="https://app.example.com/epochs/2",
        )

    assert sent is True
    args = slack_svc.post_message.call_args.args
    kwargs = slack_svc.post_message.call_args.kwargs
    assert args[1] == "C_RULE"
    assert kwargs["thread_ts"] is None
    assert "Epoch ended: No safe improvement" in args[2]
    assert "View PR" not in args[2]
    assert "<https://app.example.com/epochs/2|View epoch>" in args[2]


def test_notify_issue_epoch_ended_skips_rules_whose_filters_do_not_match() -> None:
    cluster = _cluster(source="staging", status="open")
    unrelated_rule = SimpleNamespace(
        slack_connection_id=uuid4(),
        slack_channel_id="C_PROD_ONLY",
        organization_id=cluster.project.organization_id,
        workspace_id=cluster.project.workspace_id,
        filters={"sources": ["production"]},
    )
    conn = SimpleNamespace(encrypted_credentials=b"enc")
    slack_svc = MagicMock()

    with (
        patch(
            f"{EVENTS_MOD}.ErrorFeedAlertDelivery",
            SimpleNamespace(no_workspace_objects=_fake_qs([])),
        ),
        patch(
            f"{EVENTS_MOD}.ErrorFeedAlertRule",
            SimpleNamespace(no_workspace_objects=_fake_qs([unrelated_rule])),
        ),
        patch(f"{EVENTS_MOD}._active_slack_connection", return_value=conn),
        patch(f"{SLACK_MOD}.SlackService", return_value=slack_svc),
    ):
        sent = notify_issue_epoch_ended(
            cluster=cluster,
            ending="Ready for review",
            epoch_url="https://app.example.com/epochs/4",
        )

    assert sent is False
    slack_svc.post_message.assert_not_called()


def test_notify_issue_epoch_ended_posts_nothing_when_no_thread_or_rule() -> None:
    cluster = _cluster()
    slack_svc = MagicMock()

    with (
        patch(
            f"{EVENTS_MOD}.ErrorFeedAlertDelivery",
            SimpleNamespace(no_workspace_objects=_fake_qs([])),
        ),
        patch(
            f"{EVENTS_MOD}.ErrorFeedAlertRule",
            SimpleNamespace(no_workspace_objects=_fake_qs([])),
        ),
        patch(f"{SLACK_MOD}.SlackService", return_value=slack_svc),
    ):
        sent = notify_issue_epoch_ended(
            cluster=cluster,
            ending="Stopped",
            epoch_url="https://app.example.com/epochs/3",
        )

    assert sent is False
    slack_svc.post_message.assert_not_called()


def test_notify_fix_run_completed_posts_issue_slack_notice_on_commit() -> None:
    issue = SimpleNamespace(id=uuid4())
    winner = SimpleNamespace(
        outcome=AgentFixCandidate.Outcome.WINNER,
        pull_request_url="https://github.com/org/repo/pull/99",
    )
    candidates_mgr = MagicMock()
    candidates_mgr.all.return_value = [winner]
    fix_run = SimpleNamespace(
        id=uuid4(),
        retried_from_id=None,
        attempt_of_id=None,
        environment_id=uuid4(),
        environment=SimpleNamespace(id=uuid4()),
        organization_id=uuid4(),
        workspace_id=uuid4(),
        base_agent_version_id=None,
        base_agent_version=None,
        state=AgentFixRun.State.READY,
        created_at=None,
        updated_at=None,
        notify_user_ids=[],
        candidates=candidates_mgr,
    )
    run_qs = MagicMock()
    fetched = run_qs.select_related.return_value.prefetch_related.return_value
    fetched.filter.return_value.first.return_value = fix_run
    run_qs.filter.return_value.count.return_value = 2
    run_qs.filter.return_value.exclude.return_value.update.return_value = 1
    issue_job = SimpleNamespace(
        evidence_import_id=uuid4(),
        evidence_import=SimpleNamespace(source_issue=issue),
    )
    issue_job_qs = MagicMock()
    issue_job_qs.select_related.return_value.filter.return_value.first.return_value = (
        issue_job
    )
    slack_notify = MagicMock(return_value=True)
    deferred: list[object] = []

    with (
        patch(
            f"{NOTIFY_MOD}.AgentFixRun",
            SimpleNamespace(
                no_workspace_objects=run_qs,
                State=AgentFixRun.State,
                ACTIVE_STATES=AgentFixRun.ACTIVE_STATES,
                PAUSE_STATES=AgentFixRun.PAUSE_STATES,
            ),
        ),
        patch(
            f"{NOTIFY_MOD}.AgentFixIssueJob",
            SimpleNamespace(no_workspace_objects=issue_job_qs),
        ),
        patch(f"{NOTIFY_MOD}.transaction.atomic", return_value=nullcontext()),
        patch(
            f"{NOTIFY_MOD}.transaction.on_commit",
            side_effect=deferred.append,
        ),
        patch(f"{NOTIFY_MOD}.environment_name", return_value="Support Env"),
        patch(f"{NOTIFY_MOD}._publish_epoch_webhooks"),
        patch(f"{NOTIFY_MOD}._epoch_url", return_value="https://app.example.com/e/2"),
        patch(f"{NOTIFY_MOD}.notify_issue_epoch_ended", slack_notify),
    ):
        reached = notify_fix_run_completed(fix_run.id)
        assert len(deferred) == 1
        slack_notify.assert_not_called()
        deferred[0]()  # type: ignore[operator]

    assert reached == 0
    slack_notify.assert_called_once_with(
        cluster=issue,
        ending="Ready for review",
        epoch_url="https://app.example.com/e/2",
        pr_url="https://github.com/org/repo/pull/99",
        epoch_label="Epoch 2",
    )


def test_notify_fix_run_completed_walks_retry_chain_to_root_issue_job() -> None:
    root_id = uuid4()
    attempt_id = uuid4()
    retry_id = uuid4()
    issue = SimpleNamespace(id=uuid4())
    candidates_mgr = MagicMock()
    candidates_mgr.all.return_value = []
    retry_run = SimpleNamespace(
        id=retry_id,
        retried_from_id=attempt_id,
        attempt_of_id=None,
        environment_id=uuid4(),
        environment=SimpleNamespace(id=uuid4()),
        organization_id=uuid4(),
        workspace_id=uuid4(),
        base_agent_version_id=None,
        base_agent_version=None,
        state=AgentFixRun.State.NO_IMPROVEMENT,
        created_at=None,
        updated_at=None,
        notify_user_ids=[],
        candidates=candidates_mgr,
    )
    parent_rows = {
        attempt_id: {"retried_from_id": None, "attempt_of_id": root_id},
        root_id: {"retried_from_id": None, "attempt_of_id": None},
    }

    def _run_filter(**kwargs: object) -> MagicMock:
        qs = MagicMock()
        if "id" in kwargs and "notified_at__isnull" not in kwargs:
            qs.values.return_value.first.return_value = parent_rows.get(kwargs["id"])
        qs.count.return_value = 3
        qs.exclude.return_value.update.return_value = 1
        return qs

    run_qs = MagicMock()
    fetched = run_qs.select_related.return_value.prefetch_related.return_value
    fetched.filter.return_value.first.return_value = retry_run
    run_qs.filter.side_effect = _run_filter

    issue_job = SimpleNamespace(
        evidence_import_id=uuid4(),
        evidence_import=SimpleNamespace(source_issue=issue),
    )
    issue_job_qs = MagicMock()
    issue_job_qs.select_related.return_value.filter.side_effect = lambda **kw: (
        SimpleNamespace(
            first=lambda: issue_job if kw.get("fix_run_id") == root_id else None
        )
    )
    slack_notify = MagicMock(return_value=True)

    with (
        patch(
            f"{NOTIFY_MOD}.AgentFixRun",
            SimpleNamespace(
                no_workspace_objects=run_qs,
                State=AgentFixRun.State,
                ACTIVE_STATES=AgentFixRun.ACTIVE_STATES,
                PAUSE_STATES=AgentFixRun.PAUSE_STATES,
            ),
        ),
        patch(
            f"{NOTIFY_MOD}.AgentFixIssueJob",
            SimpleNamespace(no_workspace_objects=issue_job_qs),
        ),
        patch(f"{NOTIFY_MOD}.transaction.atomic", return_value=nullcontext()),
        patch(
            f"{NOTIFY_MOD}.transaction.on_commit",
            side_effect=lambda fn: fn(),
        ),
        patch(f"{NOTIFY_MOD}.environment_name", return_value="Support Env"),
        patch(f"{NOTIFY_MOD}._publish_epoch_webhooks"),
        patch(f"{NOTIFY_MOD}._epoch_url", return_value="https://app.example.com/e/3"),
        patch(f"{NOTIFY_MOD}.notify_issue_epoch_ended", slack_notify),
    ):
        reached = notify_fix_run_completed(retry_id)

    assert reached == 0
    slack_notify.assert_called_once_with(
        cluster=issue,
        ending="No safe improvement",
        epoch_url="https://app.example.com/e/3",
        pr_url="",
        epoch_label="Epoch 3",
    )
