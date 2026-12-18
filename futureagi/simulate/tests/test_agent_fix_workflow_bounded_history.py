"""Unit tests for bounded history rollover and missing-job exit in AgentFix workflows."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from temporalio.exceptions import ActivityError, RetryState

from simulate.temporal.types.agent_fix import (
    AgentFixIssueInput,
    AgentFixIssueLook,
    AgentFixVerifyInput,
    AgentFixVerifyLook,
)
from simulate.temporal.workflows import (
    agent_fix_issue_workflow,
    agent_fix_verify_workflow,
)
from simulate.temporal.workflows.agent_fix_issue_workflow import AgentFixIssueWorkflow
from simulate.temporal.workflows.agent_fix_verify_workflow import AgentFixVerifyWorkflow


class _ContinueAsNewCalled(Exception):
    def __init__(self, arg):
        super().__init__("continue_as_new")
        self.arg = arg


def _activity_error(activity_type: str = "advance_agent_fix_issue") -> ActivityError:
    return ActivityError(
        "boom",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker-1",
        activity_type=activity_type,
        activity_id="1",
        retry_state=RetryState.MAXIMUM_ATTEMPTS_REACHED,
    )


def test_advance_issue_job_returns_true_when_job_deleted():
    from simulate.services import agent_fix_issue

    does_not_exist = agent_fix_issue.AgentFixIssueJob.DoesNotExist
    manager = MagicMock()
    manager.filter.return_value.select_related.return_value.only.return_value.first.return_value = None
    manager.select_for_update.return_value.select_related.return_value.get.side_effect = does_not_exist(
        "missing"
    )

    with (
        patch.object(agent_fix_issue.AgentFixIssueJob, "no_workspace_objects", manager),
        patch.object(agent_fix_issue.transaction, "atomic", return_value=nullcontext()),
    ):
        assert agent_fix_issue.advance_issue_job("deleted-job-id") is True


def test_agent_fix_issue_workflow_terminates_after_consecutive_errors():
    calls = 0

    async def _fake_activity(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls > 15:
            raise AssertionError("workflow looped past consecutive error cap")
        raise _activity_error("advance_agent_fix_issue")

    fake_info = SimpleNamespace(is_continue_as_new_suggested=lambda: False)
    with (
        patch.object(agent_fix_issue_workflow.workflow, "patched", return_value=True),
        patch.object(agent_fix_issue_workflow.workflow, "info", return_value=fake_info),
        patch.object(
            agent_fix_issue_workflow.workflow,
            "execute_activity",
            side_effect=_fake_activity,
        ),
        patch.object(
            agent_fix_issue_workflow.workflow, "sleep", new_callable=AsyncMock
        ),
        patch.object(agent_fix_issue_workflow.workflow, "logger", MagicMock()),
    ):
        asyncio.run(AgentFixIssueWorkflow().run(AgentFixIssueInput(job_id="job-1")))

    assert calls == agent_fix_issue_workflow._MAX_OUTAGE_ERRORS


def test_agent_fix_issue_workflow_continues_as_new_when_suggested():
    calls = 0

    async def _fake_activity(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls > 3:
            raise AssertionError("workflow did not call continue_as_new")
        return AgentFixIssueLook(done=False)

    def _fake_continue(arg):
        raise _ContinueAsNewCalled(arg)

    fake_info = SimpleNamespace(is_continue_as_new_suggested=lambda: True)
    with (
        patch.object(agent_fix_issue_workflow.workflow, "patched", return_value=True),
        patch.object(agent_fix_issue_workflow.workflow, "info", return_value=fake_info),
        patch.object(
            agent_fix_issue_workflow.workflow,
            "execute_activity",
            side_effect=_fake_activity,
        ),
        patch.object(
            agent_fix_issue_workflow.workflow, "sleep", new_callable=AsyncMock
        ),
        patch.object(
            agent_fix_issue_workflow.workflow,
            "continue_as_new",
            side_effect=_fake_continue,
        ),
    ):
        try:
            asyncio.run(
                AgentFixIssueWorkflow().run(AgentFixIssueInput(job_id="job-42"))
            )
            raise AssertionError("expected continue_as_new to be raised")
        except _ContinueAsNewCalled as exc:
            assert exc.arg == AgentFixIssueInput(job_id="job-42")

    assert calls == 1


def test_agent_fix_verify_workflow_continues_as_new_clears_recheck_prepare():
    activities_seen: list[str] = []

    async def _fake_activity(name, *_args, **_kwargs):
        activities_seen.append(name)
        if len(activities_seen) > 4:
            raise AssertionError("workflow did not call continue_as_new")
        return AgentFixVerifyLook(done=False)

    def _fake_continue(arg):
        raise _ContinueAsNewCalled(arg)

    fake_info = SimpleNamespace(is_continue_as_new_suggested=lambda: True)
    with (
        patch.object(agent_fix_verify_workflow.workflow, "patched", return_value=True),
        patch.object(
            agent_fix_verify_workflow.workflow, "info", return_value=fake_info
        ),
        patch.object(
            agent_fix_verify_workflow.workflow,
            "execute_activity",
            side_effect=_fake_activity,
        ),
        patch.object(
            agent_fix_verify_workflow.workflow,
            "wait_condition",
            new_callable=AsyncMock,
            side_effect=TimeoutError,
        ),
        patch.object(
            agent_fix_verify_workflow.workflow,
            "continue_as_new",
            side_effect=_fake_continue,
        ),
    ):
        try:
            asyncio.run(
                AgentFixVerifyWorkflow().run(
                    AgentFixVerifyInput(fix_run_id="fix-9", needs_recheck_prepare=True)
                )
            )
            raise AssertionError("expected continue_as_new to be raised")
        except _ContinueAsNewCalled as exc:
            assert exc.arg == AgentFixVerifyInput(
                fix_run_id="fix-9", needs_recheck_prepare=False
            )

    assert activities_seen == [
        "prepare_agent_fix_recheck",
        "advance_agent_fix_verify",
    ]


def test_bounded_history_patch_false_preserves_legacy_replay():
    issue_calls = 0

    async def _fake_issue_activity(*_args, **_kwargs):
        nonlocal issue_calls
        issue_calls += 1
        return AgentFixIssueLook(done=issue_calls >= 2)

    verify_calls = 0

    async def _fake_verify_activity(*_args, **_kwargs):
        nonlocal verify_calls
        verify_calls += 1
        return AgentFixVerifyLook(done=verify_calls >= 2)

    fake_info = SimpleNamespace(is_continue_as_new_suggested=lambda: True)
    continue_mock = MagicMock(side_effect=AssertionError("unexpected continue_as_new"))

    with (
        patch.object(agent_fix_issue_workflow.workflow, "patched", return_value=False),
        patch.object(agent_fix_issue_workflow.workflow, "info", return_value=fake_info),
        patch.object(
            agent_fix_issue_workflow.workflow,
            "execute_activity",
            side_effect=_fake_issue_activity,
        ),
        patch.object(
            agent_fix_issue_workflow.workflow, "sleep", new_callable=AsyncMock
        ),
        patch.object(
            agent_fix_issue_workflow.workflow, "continue_as_new", continue_mock
        ),
    ):
        asyncio.run(AgentFixIssueWorkflow().run(AgentFixIssueInput(job_id="legacy-1")))

    with (
        patch.object(agent_fix_verify_workflow.workflow, "patched", return_value=False),
        patch.object(
            agent_fix_verify_workflow.workflow, "info", return_value=fake_info
        ),
        patch.object(
            agent_fix_verify_workflow.workflow,
            "execute_activity",
            side_effect=_fake_verify_activity,
        ),
        patch.object(
            agent_fix_verify_workflow.workflow,
            "wait_condition",
            new_callable=AsyncMock,
            side_effect=TimeoutError,
        ),
        patch.object(
            agent_fix_verify_workflow.workflow, "continue_as_new", continue_mock
        ),
    ):
        asyncio.run(
            AgentFixVerifyWorkflow().run(AgentFixVerifyInput(fix_run_id="legacy-2"))
        )

    assert issue_calls == 2
    assert verify_calls == 2
    assert continue_mock.call_count == 0
