"""Unit tests for posting Error Feed Slack thread notices when an epoch ends."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from integrations.services.slack_service import SlackService
from simulate.models import AgentFixCandidate, AgentFixRun
from simulate.services.agent_fix_notify import notify_fix_run_completed
from tracer.services.feed_alerts.events import notify_issue_epoch_ended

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


def test_notify_issue_epoch_ended_posts_reply_to_alert_slack_thread() -> None:
    cluster = SimpleNamespace(
        id=uuid4(),
        project_id=uuid4(),
        project=SimpleNamespace(organization_id=uuid4(), workspace_id=uuid4()),
    )
    rule = SimpleNamespace(
        slack_connection_id=uuid4(),
        organization_id=cluster.project.organization_id,
        workspace_id=cluster.project.workspace_id,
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


def test_notify_issue_epoch_ended_falls_back_to_rule_channel_without_thread() -> None:
    cluster = SimpleNamespace(
        id=uuid4(),
        project_id=uuid4(),
        project=SimpleNamespace(organization_id=uuid4(), workspace_id=uuid4()),
    )
    rule = SimpleNamespace(
        slack_connection_id=uuid4(),
        slack_channel_id="C_RULE",
        organization_id=cluster.project.organization_id,
        workspace_id=cluster.project.workspace_id,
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


def test_notify_issue_epoch_ended_posts_nothing_when_no_thread_or_rule() -> None:
    cluster = SimpleNamespace(
        id=uuid4(),
        project_id=uuid4(),
        project=SimpleNamespace(organization_id=uuid4(), workspace_id=uuid4()),
    )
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


def test_notify_fix_run_completed_posts_issue_slack_notice_without_subscribers() -> (
    None
):
    issue = SimpleNamespace(id=uuid4())
    winner = SimpleNamespace(
        outcome=AgentFixCandidate.Outcome.WINNER,
        pull_request_url="https://github.com/org/repo/pull/99",
    )
    candidates_mgr = MagicMock()
    candidates_mgr.all.return_value = [winner]
    fix_run = SimpleNamespace(
        id=uuid4(),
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
        patch(f"{NOTIFY_MOD}.environment_name", return_value="Support Env"),
        patch(f"{NOTIFY_MOD}._publish_epoch_webhooks"),
        patch(f"{NOTIFY_MOD}._epoch_url", return_value="https://app.example.com/e/2"),
        patch(f"{NOTIFY_MOD}.notify_issue_epoch_ended", slack_notify),
    ):
        reached = notify_fix_run_completed(fix_run.id)

    assert reached == 0
    slack_notify.assert_called_once_with(
        cluster=issue,
        ending="Ready for review",
        epoch_url="https://app.example.com/e/2",
        pr_url="https://github.com/org/repo/pull/99",
        epoch_label="Epoch 2",
    )
